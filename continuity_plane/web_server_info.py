"""Discovery record for a running ``continuity web`` server.

On startup the web board writes ``<data_root>/web/server.json`` atomically with
its public URL, process id, start identity and timestamp, and removes it on
clean shutdown.  Callers use ``current_url(data_root)`` to get a link only when
that recorded process is still alive with the same identity.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .collaboration_registry import default_data_root
from . import supervisor

SERVER_INFO_SCHEMA = "context.web-server-info/v1alpha1"


def server_info_path(data_root: Path | str | None = None) -> Path:
    root = Path(data_root) if data_root is not None else default_data_root()
    return root / "web" / "server.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        with tmp.open("w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def write_server_info(
    data_root: Path | str | None,
    url: str,
    *,
    pid: int | None = None,
    pid_identity: str | None = None,
    started_at: str | None = None,
) -> dict[str, Any]:
    """Atomically record the running web board URL and process identity."""
    clean_url = str(url or "").strip().rstrip("/")
    if not clean_url:
        raise ValueError("public URL must not be empty")
    actual_pid = os.getpid() if pid is None else int(pid)
    if actual_pid <= 0:
        raise ValueError("pid must be a positive integer")
    identity = (
        supervisor._process_identity(actual_pid)
        if pid_identity is None
        else pid_identity
    )
    record: dict[str, Any] = {
        "schema_version": SERVER_INFO_SCHEMA,
        "url": clean_url,
        "pid": actual_pid,
        "pid_identity": identity,
        "started_at": started_at or datetime.now(UTC).isoformat(),
    }
    _atomic_write_json(server_info_path(data_root), record)
    return record


def read_server_info(data_root: Path | str | None = None) -> dict[str, Any] | None:
    """Read the recorded server.json if present and valid, else None."""
    path = server_info_path(data_root)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    url = data.get("url")
    pid = data.get("pid")
    if not isinstance(url, str) or not url.strip():
        return None
    if type(pid) is not int or pid <= 0:
        return None
    return data


def _pid_matches(pid: int, recorded_identity: Any) -> bool:
    if not supervisor._alive(pid):
        return False
    current_identity = supervisor._process_identity(pid)
    if isinstance(recorded_identity, str) and recorded_identity:
        return current_identity == recorded_identity
    return True


def current_url(data_root: Path | str | None = None) -> str | None:
    """Return the running web board URL only when its recorded pid is alive with the same identity."""
    info = read_server_info(data_root)
    if info is None:
        return None
    if not _pid_matches(info["pid"], info.get("pid_identity")):
        return None
    return info["url"].rstrip("/")


def remove_server_info(
    data_root: Path | str | None = None, *, pid: int | None = None
) -> bool:
    """Remove server.json on clean shutdown if it exists (and matches pid when given)."""
    path = server_info_path(data_root)
    if not path.exists():
        return False
    if pid is not None:
        info = read_server_info(data_root)
        if info is not None and info.get("pid") != pid:
            return False
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


__all__ = [
    "SERVER_INFO_SCHEMA",
    "current_url",
    "read_server_info",
    "remove_server_info",
    "server_info_path",
    "write_server_info",
]
