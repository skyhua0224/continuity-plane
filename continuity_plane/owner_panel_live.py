"""Short-lived, project-scoped credentials for the read-only owner panel API."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .collaboration_registry import _atomic_write, _locked, default_data_root

TOKEN_TTL_SECONDS = 10 * 60
STATE_SCHEMA = "context.owner-panel-token/v1alpha1"


def http_trial_enabled() -> bool:
    return os.environ.get("CONTINUITY_PANEL_HTTP_TRIAL") == "1"


def _path(data_root: Path | str | None) -> Path:
    root = Path(data_root) if data_root is not None else default_data_root()
    return root / "web" / "owner-panel-tokens.json"


def issue(data_root: Path | str | None, project_id: str, *, now: float | None = None) -> dict[str, Any]:
    """Issue a rotating bearer token that can only read one project's panel."""
    if not isinstance(project_id, str) or not project_id or len(project_id) > 128:
        raise ValueError("project_id is invalid")
    current = time.time() if now is None else float(now)
    token = secrets.token_urlsafe(32)
    path = _path(data_root)
    with _locked(path):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {"schema_version": STATE_SCHEMA, "tokens": {}}
        if not isinstance(state, dict) or state.get("schema_version") != STATE_SCHEMA or not isinstance(state.get("tokens"), dict):
            raise OSError("owner panel token store is unavailable")
        tokens = {
            digest: entry
            for digest, entry in state["tokens"].items()
            if isinstance(entry, dict)
            and entry.get("project_id") != project_id
            and isinstance(entry.get("expires_at"), (int, float))
            and entry["expires_at"] > current
        }
        expires_at = current + TOKEN_TTL_SECONDS
        tokens[hashlib.sha256(token.encode()).hexdigest()] = {
            "project_id": project_id,
            "scope": "owner-panel:read",
            "expires_at": expires_at,
        }
        _atomic_write(path, {"schema_version": STATE_SCHEMA, "tokens": tokens})
        if os.name != "nt":
            os.chmod(path, 0o600)
    return {"token": token, "expires_at": expires_at}


def authorize(data_root: Path | str | None, token: str, project_id: str, *, now: float | None = None) -> bool:
    """Check a token's project, read-only scope, and expiry."""
    if not isinstance(token, str) or not token or len(token) > 256:
        return False
    current = time.time() if now is None else float(now)
    path = _path(data_root)
    try:
        with _locked(path):
            state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return False
    if not (isinstance(state, dict) and state.get("schema_version") == STATE_SCHEMA and isinstance(state.get("tokens"), dict)):
        return False
    digest = hashlib.sha256(token.encode()).hexdigest()
    entry = None
    for stored, candidate in state["tokens"].items():
        if isinstance(stored, str) and hmac.compare_digest(stored, digest):
            entry = candidate
    return bool(
        isinstance(entry, dict)
        and entry.get("project_id") == project_id
        and entry.get("scope") == "owner-panel:read"
        and isinstance(entry.get("expires_at"), (int, float))
        and entry["expires_at"] > current
    )


def allowed_origin() -> str | None:
    """Return the one configured panel origin; wildcard CORS is never enabled."""
    raw = os.environ.get("CONTINUITY_PANEL_ALLOWED_ORIGIN", "")
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in raw):
        return None
    if raw == "null":
        return "null" if http_trial_enabled() else None
    try:
        parsed = urlsplit(raw)
        _ = parsed.port
    except ValueError:
        return None
    schemes = {"https"}
    if http_trial_enabled():
        schemes.add("http")
    if (
        parsed.scheme not in schemes
        or not parsed.netloc
        or not parsed.hostname
        or "@" in parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        return None
    return f"{parsed.scheme}://{parsed.netloc}"
