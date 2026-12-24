"""Pairing, owner sessions, and the confirmation-gated web action gateway."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from .collaboration_registry import (
    CollaborationRegistryError,
    _atomic_write,
    _ledger_path,
    _load,
    _locked,
    default_data_root,
)
from .controller_lease import _path as project_path

PAIRING_TTL_SECONDS = 5 * 60
OWNER_SESSION_TTL_SECONDS = 15 * 60
OWNER_SESSION_REFRESH_WINDOW_SECONDS = 12 * 60 * 60
PAIRING_RATE_WINDOW_SECONDS = 60
PAIRING_RATE_LIMIT = 5
PAIRING_CODE_BYTES = 18
STATE_PRUNE_SECONDS = 24 * 60 * 60
CONFIRMATION_TTL_SECONDS = 5 * 60
OWNER_SESSION_COOKIE_NAME = "continuity_owner_session"
CSRF_HEADER = "X-Continuity-CSRF"
_CSRF_LABEL = b"continuity-owner-csrf-v1"


class ActionGatewayError(ValueError):
    """A stable, non-sensitive pairing or action gateway refusal."""

    def __init__(self, code: str, message: str, *, status: int = 403) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _now() -> float:
    return time.time()


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _hash_payload(payload: Any) -> str:
    return _digest(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).isoformat()


def csrf_for_cookie(cookie: str) -> str:
    if not isinstance(cookie, str) or not cookie:
        return ""
    return hmac.new(cookie.encode("utf-8"), _CSRF_LABEL, hashlib.sha256).hexdigest()


def _state_path(data_root: Path | str | None) -> Path:
    root = Path(data_root) if data_root is not None else default_data_root()
    return root / "web" / "pairing.json"


def _default_state() -> dict[str, Any]:
    return {"schema_version": "context.web-pairing/v1alpha1", "codes": {}, "sessions": {}, "rate": {}}


def _load_state(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _default_state()
    except (OSError, UnicodeError, ValueError) as exc:
        raise ActionGatewayError("pairing_unavailable", "pairing state is unavailable", status=503) from exc
    if not isinstance(value, dict) or value.get("schema_version") != "context.web-pairing/v1alpha1":
        raise ActionGatewayError("pairing_unavailable", "pairing state is unavailable", status=503)
    if any(not isinstance(value.get(key), dict) for key in ("codes", "sessions", "rate")):
        raise ActionGatewayError("pairing_unavailable", "pairing state is unavailable", status=503)
    return value


def _prune_pairing_state(state: dict[str, Any], current: float) -> None:
    cutoff = current - STATE_PRUNE_SECONDS
    state["codes"] = {
        key: value
        for key, value in state["codes"].items()
        if isinstance(value, dict)
        and float(value.get("expires_at", 0)) > current
        and float(value.get("issued_at", 0)) >= cutoff
        and not value.get("used")
    }
    state["sessions"] = {
        key: value
        for key, value in state["sessions"].items()
        if isinstance(value, dict)
        and float(value.get("expires_at", 0)) > current
        and float(value.get("paired_at", value.get("issued_at", 0))) >= cutoff
        and not value.get("revoked")
    }
    state["rate"] = {
        owner: [float(item) for item in values if current - float(item) < PAIRING_RATE_WINDOW_SECONDS]
        for owner, values in state["rate"].items()
        if isinstance(values, list)
    }


def _save_state(path: Path, state: dict[str, Any], *, now: float | None = None) -> None:
    _prune_pairing_state(state, _now() if now is None else now)
    _atomic_write(path, state)


def _require_projects(
    data_root: Path | str | None,
    *,
    owner: str,
    project_ids: Iterable[str] | None,
    token: str | None,
    local_operator: bool = False,
) -> tuple[str, ...]:
    if not isinstance(owner, str) or not owner.strip() or len(owner) > 256:
        raise ActionGatewayError("invalid_owner", "owner is invalid", status=400)
    projects = tuple(dict.fromkeys(str(item) for item in (project_ids or ())))
    if not projects or any(not item.strip() for item in projects):
        raise ActionGatewayError("invalid_project", "at least one project_id is required", status=400)
    from .controller_lease import active_owner, require, resolve_token

    for project_id in projects:
        try:
            if local_operator:
                # The person at the terminal has no controller token: the controller keeps it.
                # Pairing still needs a live lease, and every write re-checks that lease.
                if active_owner(data_root, project_id) != owner:
                    raise ValueError("controller lease is unavailable")
                continue
            if not resolve_token(data_root, project_id, token):
                raise ActionGatewayError(
                    "controller_token_required",
                    "run this in your own terminal on the Continuity host (over SSH use `ssh -t`), "
                    "or pass the controller token",
                    status=403,
                )
            lease = require(data_root, project_id, owner=owner, token=token)
            if not lease:
                raise ValueError("controller lease is unavailable")
        except ActionGatewayError:
            raise
        except Exception as exc:
            raise ActionGatewayError("lease_invalid", "controller lease is not held by this owner", status=403) from exc
    return projects


def issue_pairing_code(
    data_root: Path | str | None = None,
    *,
    owner: str,
    project_ids: Iterable[str] | None = None,
    token: str | None = None,
    project_id: str | None = None,
    now: float | None = None,
    local_operator: bool = False,
) -> dict[str, Any]:
    """Create a one-time code for each project with a live controller lease.

    A controller proves the lease with its token. ``local_operator`` is for a person at a
    terminal on the state host, who does not hold that token.
    """
    if project_ids is None and project_id is not None:
        project_ids = (project_id,)
    projects = _require_projects(
        data_root, owner=owner, project_ids=project_ids, token=token, local_operator=local_operator
    )
    current = _now() if now is None else float(now)
    path = _state_path(data_root)
    with _locked(path):
        state = _load_state(path)
        rate = [
            float(item)
            for item in state["rate"].get(owner, [])
            if current - float(item) < PAIRING_RATE_WINDOW_SECONDS
        ]
        if len(rate) >= PAIRING_RATE_LIMIT:
            raise ActionGatewayError("pairing_rate_limited", "pairing requests are temporarily limited", status=429)
        code = secrets.token_urlsafe(PAIRING_CODE_BYTES)
        state["codes"][_digest(code)] = {
            "owner": owner,
            "projects": list(projects),
            "issued_at": current,
            "expires_at": current + PAIRING_TTL_SECONDS,
            "used": False,
        }
        state["rate"][owner] = rate + [current]
        _save_state(path, state, now=current)
    return {
        "code": code,
        "owner": owner,
        "projects": list(projects),
        "issued_at": _timestamp(current),
        "expires_at": _timestamp(current + PAIRING_TTL_SECONDS),
        "expires_in": PAIRING_TTL_SECONDS,
    }


def _session_for_cookie(state: dict[str, Any], cookie: str, current: float) -> dict[str, Any] | None:
    if not cookie:
        return None
    key = _digest(cookie)
    session = state["sessions"].get(key)
    if not isinstance(session, dict) or session.get("revoked"):
        return None
    try:
        if float(session["expires_at"]) <= current:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    if not session.get("session_id"):
        identity = "\n".join((str(session.get("owner") or ""), str(session.get("paired_at") or ""), *map(str, session.get("projects") or ())))
        session["session_id"] = "legacy-" + _digest(identity)
    return {**session, "session_key": key, "cookie": cookie}


def _session_response(session: dict[str, Any], cookie: str) -> dict[str, Any]:
    return {
        "cookie": cookie,
        "csrf": csrf_for_cookie(cookie),
        "session_id": session["session_id"],
        "owner": session["owner"],
        "projects": list(session["projects"]),
        "principal": principal_for_owner(session["owner"]),
        "expires_at": _timestamp(float(session["expires_at"])),
        "expires_in": max(0, int(float(session["expires_at"]) - _now())),
    }


def consume_pairing_code(data_root: Path | str | None, code: str, *, now: float | None = None) -> dict[str, Any]:
    """Atomically consume a code and return a cookie value only to the caller."""
    if not isinstance(code, str) or not code.strip() or len(code) > 256:
        raise ActionGatewayError("invalid_pairing_code", "pairing code is invalid", status=400)
    current = _now() if now is None else float(now)
    path = _state_path(data_root)
    with _locked(path):
        state = _load_state(path)
        key = _digest(code.strip())
        record = state["codes"].get(key)
        try:
            expired = float(record.get("expires_at", 0)) <= current if isinstance(record, dict) else True
        except (TypeError, ValueError):
            expired = True
        if not isinstance(record, dict) or record.get("used") or expired:
            raise ActionGatewayError("pairing_code_invalid", "pairing code is invalid or expired", status=401)
        cookie = secrets.token_urlsafe(32)
        session = {
            "session_id": secrets.token_urlsafe(24),
            "owner": record["owner"],
            "projects": list(record["projects"]),
            "paired_at": current,
            "expires_at": current + OWNER_SESSION_TTL_SECONDS,
            "refresh_until": current + OWNER_SESSION_REFRESH_WINDOW_SECONDS,
            "revoked": False,
        }
        state["codes"].pop(key, None)
        state["sessions"][_digest(cookie)] = session
        _save_state(path, state, now=current)
    return _session_response(session, cookie)


def _load_session(data_root: Path | str | None, cookie: str, csrf: str | None) -> dict[str, Any]:
    path = _state_path(data_root)
    try:
        with _locked(path):
            state = _load_state(path)
    except (FileNotFoundError, OSError, ValueError, ActionGatewayError) as exc:
        raise ActionGatewayError("session_required", "owner session is required", status=401) from exc
    session = _session_for_cookie(state, cookie, _now())
    if session is None:
        raise ActionGatewayError("session_required", "owner session is required", status=401)
    if not csrf or not hmac.compare_digest(csrf_for_cookie(cookie), csrf):
        raise ActionGatewayError("csrf_invalid", "CSRF validation failed", status=403)
    return session


def refresh_session(data_root: Path | str | None, cookie: str, csrf: str | None) -> dict[str, Any]:
    current = _now()
    path = _state_path(data_root)
    with _locked(path):
        state = _load_state(path)
        session = _session_for_cookie(state, cookie, current)
        if session is None or not csrf or not hmac.compare_digest(csrf_for_cookie(cookie), csrf):
            raise ActionGatewayError("session_required", "owner session is required", status=401)
        new_cookie = secrets.token_urlsafe(32)
        expiry = min(current + OWNER_SESSION_TTL_SECONDS, float(session["refresh_until"]))
        if expiry <= current:
            raise ActionGatewayError("session_expired", "owner session refresh window expired", status=401)
        refreshed = {key: value for key, value in session.items() if key not in {"session_key", "cookie"}}
        refreshed.update({"session_id": session["session_id"], "paired_at": session["paired_at"], "expires_at": expiry, "revoked": False})
        state["sessions"].pop(_digest(cookie), None)
        state["sessions"][_digest(new_cookie)] = refreshed
        _save_state(path, state, now=current)
    return _session_response(refreshed, new_cookie)


def revoke_session(data_root: Path | str | None, cookie: str) -> bool:
    path = _state_path(data_root)
    with _locked(path):
        state = _load_state(path)
        removed = state["sessions"].pop(_digest(cookie or ""), None) is not None
        _save_state(path, state)
    return removed


def revoke_owner_sessions(data_root: Path | str | None, *, owner: str, project_ids: Iterable[str], token: str | None = None, project_id: str | None = None) -> int:
    if project_ids is None and project_id is not None:
        project_ids = (project_id,)
    projects = _require_projects(data_root, owner=owner, project_ids=project_ids, token=token)
    path = _state_path(data_root)
    removed = 0
    with _locked(path):
        state = _load_state(path)
        for key, session in list(state["sessions"].items()):
            if isinstance(session, dict) and session.get("owner") == owner and set(session.get("projects", ())) & set(projects):
                state["sessions"].pop(key, None)
                removed += 1
        _save_state(path, state)
    return removed


def principal_for_owner(owner: str) -> str:
    return "mcp-controller:" + owner


# What the owner reads and confirms. Worker progress, reports and timestamps
# change constantly on a running card and must not void a confirmation.
_REVISION_TASK_FIELDS = ("title", "objective", "status", "assignee", "priority", "dependencies", "exit_criteria")
_REVISION_DETAIL_FIELDS = ("body_sha256", "amendments")


def _card_revision(data_root: Path, project_id: str, task_id: str) -> str:
    ledger = _load(_ledger_path(data_root, project_id)) or {}
    task = next((item for item in ledger.get("tasks", []) if isinstance(item, dict) and item.get("task_id") == task_id), None)
    if task is None:
        raise ActionGatewayError("scope_invalid", "task is outside the project scope", status=403)
    details = (ledger.get("task_details") or {}).get(task_id) or {}
    amendments = [
        {"n": item.get("n"), "text": item.get("text")}
        for item in details.get("amendments") or []
        if isinstance(item, dict)
    ]
    return _hash_payload(
        {
            "task": {key: task.get(key) for key in _REVISION_TASK_FIELDS},
            "details": {**{key: details.get(key) for key in _REVISION_DETAIL_FIELDS}, "amendments": amendments},
        }
    )


def _project_root(data_root: Path, project_id: str) -> Path:
    from .collaboration_registry import list_projects

    project = next((item for item in list_projects(data_root) if item.get("project_id") == project_id), None)
    if project is None:
        raise ActionGatewayError("scope_invalid", "project is outside the session scope", status=403)
    return Path(str(project["control_root"]))


def _todo_document(data_root: Path, project_id: str) -> dict[str, Any] | None:
    from .intent_todo import load_queue

    return load_queue(_project_root(data_root, project_id), data_root)


def _todo_revision(data_root: Path, project_id: str) -> str:
    document = _todo_document(data_root, project_id) or {}
    items = document.get("items")
    if not isinstance(items, list):
        items = []
    if document.get("card_projection"):
        items = [
            {key: item.get(key) for key in ("item_id", "title", "task_id", "order")}
            for item in items
            if isinstance(item, dict)
        ]
    return _hash_payload({"items": items})


def _question(data_root: Path, project_id: str, question_id: str) -> dict[str, Any]:
    from .owner_questions import get_question

    item = get_question(data_root, project_id=project_id, question_id=question_id)
    if item is None:
        raise ActionGatewayError("question_unknown", "question does not exist", status=404)
    if item.get("status") != "open":
        if item.get("status") == "expired":
            raise ActionGatewayError("question_expired", "question has expired", status=409)
        raise ActionGatewayError("question_answered", "question has already been answered", status=409)
    try:
        expires = datetime.fromisoformat(str(item.get("expires_at")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        expires = datetime.now(UTC)
    if expires <= datetime.now(UTC):
        raise ActionGatewayError("question_expired", "question has expired", status=409)
    return item


def _question_revision(item: dict[str, Any]) -> str:
    return _hash_payload({key: item.get(key) for key in ("question_id", "question", "options", "recommended", "status", "expires_at")})


class ActionGateway:
    """Confirmation-gated web mutations backed by the local collaboration ledger."""

    def __init__(self, data_root: Path | str | None = None) -> None:
        self.data_root = Path(data_root) if data_root is not None else default_data_root()
        self.path = self.data_root / "web" / "action-gateway.json"
        self.audit_path = self.data_root / "web" / "action-audit.jsonl"

    def _session(self, cookie: str, csrf: str | None) -> dict[str, Any]:
        return _load_session(self.data_root, cookie, csrf)

    def session_info(self, cookie: str) -> dict[str, Any] | None:
        path = _state_path(self.data_root)
        try:
            with _locked(path):
                session = _session_for_cookie(_load_state(path), cookie, _now())
        except (OSError, ValueError, ActionGatewayError):
            return None
        return _session_response(session, cookie) if session else None

    def _lease(self, project_id: str, session: dict[str, Any]) -> dict[str, Any]:
        if project_id not in session.get("projects", ()):
            raise ActionGatewayError("session_project_mismatch", "owner session is not paired to this project", status=403)
        try:
            document = _load(project_path(self.data_root, project_id)) or {}
            lease = document.get("controller_lease") or {}
            expired = float(lease.get("expires_at", 0)) <= _now()
        except (OSError, ValueError, KeyError, AttributeError, TypeError, CollaborationRegistryError) as exc:
            raise ActionGatewayError("lease_required", "controller lease is unavailable", status=403) from exc
        if not lease or lease.get("owner") != session.get("owner") or expired:
            raise ActionGatewayError("lease_invalid", "controller lease is not held by this session", status=403)
        return lease

    def _validate_amend(self, project_id: str, payload: Any) -> tuple[dict[str, Any], str, dict[str, Any], str]:
        if not isinstance(payload, dict) or set(payload) != {"action", "task_id", "text"}:
            raise ActionGatewayError("payload_invalid", "action payload fields are invalid", status=400)
        task_id, text = payload.get("task_id"), payload.get("text")
        if not isinstance(task_id, str) or not task_id or len(task_id) > 128:
            raise ActionGatewayError("payload_invalid", "task_id is invalid", status=400)
        if not isinstance(text, str) or not text.strip() or len(text) > 1000:
            raise ActionGatewayError("payload_invalid", "text is invalid", status=400)
        try:
            ledger = _load(_ledger_path(self.data_root, project_id)) or {}
            task = next((item for item in ledger.get("tasks", []) if isinstance(item, dict) and item.get("task_id") == task_id), None)
            if task is None:
                raise ActionGatewayError("scope_invalid", "task is outside the project scope", status=403)
            target_revision = _card_revision(self.data_root, project_id, task_id)
        except ActionGatewayError:
            raise
        except (OSError, ValueError, KeyError, TypeError, CollaborationRegistryError) as exc:
            raise ActionGatewayError("scope_unavailable", "project scope is unavailable", status=503) from exc
        scope = "card:" + task_id
        from .worker_amendments import running_job

        job_id = running_job(self.data_root, project_id, task_id)
        return payload, scope, {"operation": "amend", "project_id": project_id, "task_id": task_id, "title": str(task.get("title") or "")[:256], "text": text, "scope": scope, "running_job": job_id, "delivery": "worker next tool call" if job_id else "next run"}, target_revision

    def _validate_follow_up(self, project_id: str, payload: Any) -> tuple[dict[str, Any], str, dict[str, Any], str]:
        checked, scope, preview, revision = self._validate_amend(
            project_id, {**payload, "action": "amend"}
        )
        from .worker_amendments import running_job

        job_id = running_job(self.data_root, project_id, checked["task_id"])
        return payload, scope, {
            **preview,
            "operation": "follow_up",
            "running_job": job_id,
            "delivery": "worker next tool call; no job is started or resumed",
        }, revision

    def _validate_todo(self, project_id: str, payload: Any) -> tuple[dict[str, Any], str, dict[str, Any], str]:
        action = payload.get("action") if isinstance(payload, dict) else None
        if action not in {"todo_add", "todo_edit", "todo_set_done", "todo_remove"}:
            raise ActionGatewayError("payload_invalid", "todo action is invalid", status=400)
        required = {"action", "text"} if action == "todo_add" else {"action", "item_id"}
        if action == "todo_add" and isinstance(payload, dict) and "task_id" in payload:
            required.add("task_id")
        if action == "todo_edit":
            required.add("text")
        if not isinstance(payload, dict) or set(payload) != required:
            raise ActionGatewayError("payload_invalid", "todo payload fields are invalid", status=400)
        if "text" in payload and (not isinstance(payload["text"], str) or not payload["text"].strip() or len(payload["text"].encode("utf-8")) > 512):
            raise ActionGatewayError("payload_invalid", "todo text must be 512 bytes or fewer", status=400)
        document = _todo_document(self.data_root, project_id)
        items = (document or {}).get("items") or []
        item = next((row for row in items if isinstance(row, dict) and row.get("item_id") == payload.get("item_id")), None)
        if action != "todo_add" and item is None:
            raise ActionGatewayError("todo_unknown", "todo item does not exist", status=404)
        if action in {"todo_edit", "todo_remove"} and document and document.get("card_projection"):
            raise ActionGatewayError("todo_projected", "card-projected todo items cannot be edited or removed", status=409)
        task_id = payload.get("task_id") if action == "todo_add" else None
        if task_id is not None:
            ledger = _load(_ledger_path(self.data_root, project_id)) or {}
            if not isinstance(task_id, str) or not any(isinstance(row, dict) and row.get("task_id") == task_id for row in ledger.get("tasks", [])):
                raise ActionGatewayError("scope_invalid", "task is outside the project scope", status=403)
        scope = "todo:" + project_id
        return payload, scope, {"operation": action, "project_id": project_id, "scope": scope, "todo": item, "text": payload.get("text"), "task_id": task_id, "card_projection": bool((document or {}).get("card_projection"))}, _todo_revision(self.data_root, project_id)

    def _validate_question(self, project_id: str, payload: Any) -> tuple[dict[str, Any], str, dict[str, Any], str]:
        action = payload.get("action") if isinstance(payload, dict) else None
        if action not in {"question_answer", "question_skip"} or not isinstance(payload.get("question_id"), str):
            raise ActionGatewayError("payload_invalid", "question payload fields are invalid", status=400)
        allowed = {"action", "question_id"} | ({"option_id", "text"} if action == "question_answer" else set())
        if set(payload) - allowed or (action == "question_answer" and "option_id" not in payload):
            raise ActionGatewayError("payload_invalid", "question payload fields are invalid", status=400)
        item = _question(self.data_root, project_id, payload["question_id"])
        selected = None
        if action == "question_answer":
            option_id = payload.get("option_id")
            options = item.get("options") or []
            if option_id == "other":
                selected = str(payload.get("text") or "").strip()
                if not selected:
                    raise ActionGatewayError("option_invalid", "other text is required", status=400)
            elif isinstance(option_id, str) and option_id in options:
                selected = option_id
            elif isinstance(option_id, str) and (
                option_id.isdigit() or option_id.startswith("option-") and option_id[7:].isdigit()
            ):
                index = int(option_id if option_id.isdigit() else option_id[7:])
                if index < len(options):
                    selected = options[index]
                else:
                    raise ActionGatewayError("option_invalid", "question option is invalid", status=400)
            else:
                raise ActionGatewayError("option_invalid", "question option is invalid", status=400)
            if len(selected) > 1000:
                raise ActionGatewayError("option_invalid", "answer is too long", status=400)
        scope = "question:" + payload["question_id"]
        normalized = {**payload, "answer": selected} if selected is not None else payload
        return normalized, scope, {"operation": action, "project_id": project_id, "scope": scope, "question": item, "answer": selected}, _question_revision(item)

    def _validate_payload(self, project_id: str, payload: Any) -> tuple[dict[str, Any], str, dict[str, Any], str]:
        if not isinstance(payload, dict):
            raise ActionGatewayError("payload_invalid", "action payload fields are invalid", status=400)
        action = payload.get("action")
        if action == "amend":
            return self._validate_amend(project_id, payload)
        if action == "follow_up":
            return self._validate_follow_up(project_id, payload)
        if action in {"todo_add", "todo_edit", "todo_set_done", "todo_remove"}:
            return self._validate_todo(project_id, payload)
        if action in {"question_answer", "question_skip"}:
            return self._validate_question(project_id, payload)
        raise ActionGatewayError("action_out_of_scope", "action is not enabled for the web gateway", status=403)

    def _execute_amend(self, project_id: str, payload: dict[str, Any], principal: str) -> dict[str, Any]:
        from .worker_amendments import amend

        return amend(
            self.data_root,
            project_id=project_id,
            task_id=payload["task_id"],
            text=payload["text"],
            actor=principal,
        )

    def _execute_follow_up(self, project_id: str, payload: dict[str, Any], principal: str) -> dict[str, Any]:
        return self._execute_amend(project_id, {**payload, "action": "amend"}, principal)

    def _execute_todo(self, project_id: str, payload: dict[str, Any], principal: str) -> dict[str, Any]:
        from .intent_todo import add_item, complete_item, edit_item, remove_item

        root = _project_root(self.data_root, project_id)
        action = payload["action"]
        if action == "todo_add":
            document = add_item(root, payload["text"], data_root=self.data_root)
            if payload.get("task_id"):
                from .intent_todo import link_item

                document = link_item(root, document["items"][-1]["item_id"], payload["task_id"], data_root=self.data_root)
        elif action == "todo_edit":
            document = edit_item(root, payload["item_id"], payload["text"], data_root=self.data_root)
        elif action == "todo_set_done":
            document = complete_item(root, payload["item_id"], result="owner completed", data_root=self.data_root)
        else:
            document = remove_item(root, payload["item_id"], data_root=self.data_root)
        return {"status": "todo_updated", "action": action, "items": document.get("items", [])}

    def _execute_question(self, project_id: str, payload: dict[str, Any], principal: str) -> dict[str, Any]:
        from .owner_questions import answer, skip

        if payload["action"] == "question_skip":
            result = skip(self.data_root, project_id=project_id, question_id=payload["question_id"], via=principal)
        else:
            result = answer(self.data_root, project_id=project_id, question_id=payload["question_id"], text=payload["answer"], via=principal, answered_by="owner")
        if not result.get("accepted"):
            raise ActionGatewayError("question_answered", "question has already been answered", status=409)
        return result

    def _gateway_state(self, *, require_existing: bool = False) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if require_existing:
                raise ActionGatewayError("gateway_unavailable", "action gateway state is unavailable", status=503)
            value = {}
        except (OSError, UnicodeError, ValueError) as exc:
            raise ActionGatewayError("gateway_unavailable", "action gateway state is unavailable", status=503) from exc
        if not isinstance(value, dict) or any(not isinstance(value.get(key, {}), dict) for key in ("confirmations", "idempotency")):
            raise ActionGatewayError("gateway_unavailable", "action gateway state is unavailable", status=503)
        value.setdefault("confirmations", {})
        value.setdefault("idempotency", {})
        return value

    def _save_gateway_state(self, state: dict[str, Any], *, now: float | None = None) -> None:
        current = _now() if now is None else now
        cutoff = current - STATE_PRUNE_SECONDS
        state["confirmations"] = {key: value for key, value in state["confirmations"].items() if isinstance(value, dict) and float(value.get("created_at", value.get("expires_at", 0))) >= cutoff}
        state["idempotency"] = {key: value for key, value in state["idempotency"].items() if isinstance(value, dict) and float(value.get("created_at", 0)) >= cutoff}
        _atomic_write(self.path, state)

    def prepare(self, *, cookie: str, csrf: str | None, project_id: str, payload: Any, scope: str | None = None) -> dict[str, Any]:
        session, lease = self._session(cookie, csrf), None
        lease = self._lease(project_id, session)
        normalized, expected_scope, preview, target_revision = self._validate_payload(project_id, payload)
        if scope is not None and scope != expected_scope:
            raise ActionGatewayError("scope_invalid", "requested scope does not match the action", status=403)
        confirmation = secrets.token_urlsafe(32)
        current = _now()
        record = {"session_id": session["session_id"], "principal": principal_for_owner(str(session["owner"])), "project_id": project_id, "payload_sha256": _hash_payload(normalized), "target_revision": target_revision, "scope": expected_scope, "lease_fence": lease.get("fence"), "created_at": current, "expires_at": current + CONFIRMATION_TTL_SECONDS, "used": False}
        with _locked(self.path):
            state = self._gateway_state()
            state["confirmations"][_digest(confirmation)] = record
            self._save_gateway_state(state, now=current)
        return {"confirmation_token": confirmation, "preview": preview, "payload_sha256": record["payload_sha256"], "revision": target_revision, "scope": expected_scope, "principal": record["principal"], "expires_at": _timestamp(record["expires_at"])}

    def _append_audit(self, event: dict[str, Any]) -> None:
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with _locked(self.audit_path):
            with self.audit_path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())

    def audit_events(self) -> list[dict[str, Any]]:
        try:
            rows = self.audit_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        return [json.loads(row) for row in rows if row.strip()]

    def commit(self, *, cookie: str, csrf: str | None, project_id: str, payload: Any, scope: str, confirmation_token: str, idempotency_key: str) -> dict[str, Any]:
        session = self._session(cookie, csrf)
        lease = self._lease(project_id, session)
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 256:
            raise ActionGatewayError("idempotency_invalid", "Idempotency-Key is required", status=400)
        request_key = _digest(str(session["session_id"]) + ":" + idempotency_key)
        raw_payload_hash = _hash_payload(payload)
        with _locked(self.path):
            state = self._gateway_state(require_existing=True)
            previous = state["idempotency"].get(request_key)
            if isinstance(previous, dict):
                expected_hash = previous.get("request_payload_sha256", previous.get("payload_sha256"))
                if expected_hash != raw_payload_hash or previous.get("project_id") != project_id:
                    raise ActionGatewayError("idempotency_conflict", "Idempotency-Key was reused for another request", status=409)
                if previous.get("status") == "pending":
                    raise ActionGatewayError("outcome_unknown", "action outcome is unknown; do not retry", status=409)
                return previous["result"]
        normalized, expected_scope, _preview, target_revision = self._validate_payload(project_id, payload)
        if scope != expected_scope:
            raise ActionGatewayError("scope_invalid", "requested scope does not match the action", status=403)
        payload_hash = _hash_payload(normalized)
        confirmation_key = _digest(confirmation_token)
        current = _now()
        with _locked(self.path):
            state = self._gateway_state(require_existing=True)
            previous = state["idempotency"].get(request_key)
            if isinstance(previous, dict):
                if previous.get("payload_sha256") != payload_hash or previous.get("project_id") != project_id:
                    raise ActionGatewayError("idempotency_conflict", "Idempotency-Key was reused for another request", status=409)
                if previous.get("status") == "pending":
                    raise ActionGatewayError("outcome_unknown", "action outcome is unknown; do not retry", status=409)
                return previous["result"]
            record = state["confirmations"].get(confirmation_key)
            if not isinstance(record, dict):
                raise ActionGatewayError("confirmation_invalid", "confirmation is invalid or expired", status=409)
            if record.get("used") or float(record.get("expires_at", 0)) <= current:
                raise ActionGatewayError("confirmation_expired", "confirmation is invalid or expired", status=409)
            if record.get("session_id") != session.get("session_id") or record.get("principal") != principal_for_owner(str(session["owner"])):
                raise ActionGatewayError("principal_mismatch", "confirmation principal does not match the session", status=403)
            if record.get("project_id") != project_id or record.get("scope") != scope:
                raise ActionGatewayError("scope_invalid", "confirmation scope does not match the request", status=403)
            if record.get("payload_sha256") != payload_hash:
                raise ActionGatewayError("payload_changed", "action payload changed after prepare", status=409)
            if record.get("target_revision") != target_revision:
                raise ActionGatewayError("revision_changed", "target card revision changed after prepare", status=409)
            if record.get("lease_fence") != lease.get("fence"):
                raise ActionGatewayError("lease_changed", "controller lease changed after prepare", status=409)
            before = copy.deepcopy(state)
            intent = {"event": "web_action_intent", "status": "pending", "project_id": project_id, "action": normalized["action"], "task_id": normalized.get("task_id"), "question_id": normalized.get("question_id"), "item_id": normalized.get("item_id"), "payload_sha256": payload_hash, "principal": principal_for_owner(str(session["owner"])), "idempotency_key_sha256": _digest(idempotency_key), "observed_at": _timestamp(current)}
            record["used"] = True
            state["confirmations"][confirmation_key] = record
            state["idempotency"][request_key] = {"project_id": project_id, "payload_sha256": payload_hash, "request_payload_sha256": raw_payload_hash, "created_at": current, "status": "pending", "result": None}
            try:
                self._save_gateway_state(state, now=current)
                self._append_audit(intent)
            except Exception as exc:
                try:
                    _atomic_write(self.path, before)
                except Exception as rollback_exc:
                    raise ActionGatewayError("gateway_unavailable", "action gateway is unavailable", status=503) from rollback_exc
                raise ActionGatewayError("gateway_unavailable", "action gateway is unavailable", status=503) from exc
        try:
            executors = {
                "amend": self._execute_amend,
                "follow_up": self._execute_follow_up,
                "todo_add": self._execute_todo,
                "todo_edit": self._execute_todo,
                "todo_set_done": self._execute_todo,
                "todo_remove": self._execute_todo,
                "question_answer": self._execute_question,
                "question_skip": self._execute_question,
            }
            result = executors[normalized["action"]](
                project_id,
                normalized,
                principal_for_owner(str(session["owner"])),
            )
        except Exception as exc:
            error_code = exc.code if isinstance(exc, ActionGatewayError) else "action_failed"
            message = str(exc) if isinstance(exc, ActionGatewayError) else "action could not be applied"
            outcome = {"status": "failed", "error": error_code, "message": message, "audit": intent}
            try:
                self._finish(request_key, outcome, {**intent, "event": "web_action_outcome", "status": "failed"})
            except Exception as finish_exc:
                raise ActionGatewayError("outcome_unknown", "action outcome is unknown; do not retry", status=409) from finish_exc
            if isinstance(exc, ActionGatewayError):
                raise
            raise ActionGatewayError("action_failed", "action could not be applied", status=409) from exc
        outcome = {"status": "committed", "result": result, "audit": intent}
        try:
            self._finish(request_key, outcome, {**intent, "event": "web_action_outcome", "status": "committed"})
        except ActionGatewayError:
            raise
        except Exception as exc:
            raise ActionGatewayError("outcome_unknown", "action outcome is unknown; do not retry", status=409) from exc
        return outcome

    def _finish(self, request_key: str, outcome: dict[str, Any], audit: dict[str, Any]) -> None:
        self._append_audit(audit)
        with _locked(self.path):
            state = self._gateway_state(require_existing=True)
            record = state["idempotency"].get(request_key)
            if not isinstance(record, dict) or record.get("status") != "pending":
                raise ActionGatewayError("outcome_unknown", "action outcome is unknown; do not retry", status=409)
            record.update({"status": outcome["status"], "result": outcome})
            self._save_gateway_state(state)


__all__ = ["ActionGateway", "ActionGatewayError", "CSRF_HEADER", "OWNER_SESSION_COOKIE_NAME", "OWNER_SESSION_TTL_SECONDS", "PAIRING_RATE_LIMIT", "PAIRING_TTL_SECONDS", "consume_pairing_code", "csrf_for_cookie", "issue_pairing_code", "principal_for_owner", "refresh_session", "revoke_owner_sessions", "revoke_session"]
