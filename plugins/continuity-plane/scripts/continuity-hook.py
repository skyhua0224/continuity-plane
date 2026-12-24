#!/usr/bin/env python3
"""Codex lifecycle bridge with bounded output and sanitized local telemetry."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import socket
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


MAX_PACKET_BYTES = 8 * 1024
MAX_CONTEXT_BYTES = 12 * 1024
GLOBAL_RULES_MAX_SNAPSHOT_BYTES = 128 * 1024
GLOBAL_RULES_MAX_CONTEXT_BYTES = 11_000
GLOBAL_RULES_STATE_SCHEMA = "context.codex-global-rules-session/v1alpha1"
MAX_TRANSCRIPT_TAIL_BYTES = 2 * 1024 * 1024
COMMAND_TIMEOUT_SECONDS = 3
RECOVERY_WINDOW_SECONDS = 5 * 60
RECOVERY_READ_BUDGET_BYTES = 12 * 1024
EFFECT_INTENT_SECONDS = 2 * 60
CONTINUATION_PENDING_SCHEMA = "context.codex-continuation-pending/v1alpha1"
CONTINUATION_PENDING_TTL_SECONDS = 10 * 60
OPERATION_SAMPLE_RATE_DEFAULT = 16
OPERATION_SAMPLE_RATE_MAX = 64
RECOVERY_RULE_IDS = [
    "continuity.answer.bounded",
    "continuity.answer.direct",
    "continuity.answer.no-recovery-narration",
    "continuity.effect.read-only",
    "continuity.question.intent-scoped",
    "continuity.execution.explicit-wins",
    "continuity.resume.bounded-read",
    "continuity.resume.current-state",
    "continuity.work.sticky",
]
SESSION_BINDING_SCHEMA = "context.codex-session-project-bindings/v1alpha1"
CONTINUITY_RESUME_TOOL = "mcp__continuity__continuity_resume"
CONTINUITY_RESUME_TOOLS = {
    CONTINUITY_RESUME_TOOL,
    "continuity_resume",
    "continuity/continuity_resume",
}
DELIVERY_WORKSPACE_REGISTRY_SCHEMA = (
    "context.delivery-workspace-registry/v1alpha1"
)

_EFFECT_PATTERNS = (
    (
        "source-control",
        re.compile(
            r"(?:^|[;&|]\s*)(?:git\s+(?:add|commit|push|merge|rebase|reset)\b|"
            r"git\s+tag\s+(?!(?:-l|--list|--contains|--points-at|--merged|"
            r"--no-merged|--sort|--format)\b)|"
            r"tea\s+(?:pulls?\s+(?:create|merge)|releases?)|"
            r"gh\s+(?:pr\s+(?:create|merge)|release\s+(?:create|delete|edit|upload))|"
            r"glab\s+(?:mr\s+(?:create|merge)|release\s+(?:create|delete|update|upload)))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "deployment",
        re.compile(
            r"(?:^|[;&|]\s*)(?:kubectl\s+(?:apply|delete|patch|replace|rollout|scale|set)|"
            r"helm\s+(?:install|upgrade|uninstall|rollback)|"
            r"docker\s+compose\s+(?:up|down|restart)|"
            r"systemctl\s+(?:start|stop|restart|enable|disable)|"
            r"terraform\s+(?:apply|destroy|import)|ansible-playbook\b|"
            r"azd\s+(?:up|deploy)|wrangler\s+deploy|vercel\s+(?:deploy|--prod)|"
            r"(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"
            r"(?:\S*/)?deploy(?:[-_][a-z0-9.-]+)?\.sh\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "remote-effect",
        re.compile(r"(?:^|[;&|]\s*)(?:ssh|scp)\b", re.IGNORECASE),
    ),
    (
        "package-publish",
        re.compile(
            r"(?:^|[;&|]\s*)(?:npm\s+publish|pnpm\s+publish|yarn\s+npm\s+publish|"
            r"twine\s+upload|cargo\s+publish|python\s+-m\s+twine\s+upload)\b",
            re.IGNORECASE,
        ),
    ),
)

_RECOVERY_SOURCE_RE = re.compile(
    r"(?:^|[/\\\s'\"])(?:MASTER|STATUS(?:\.current)?|AGENTS)\.md"
    r"(?:$|[/\\\s'\"])|"
    r"(?:^|[/\\\s'\"])SKILL\.md(?:$|[/\\\s'\"])",
    re.IGNORECASE,
)
_WHOLE_FILE_READERS = {"cat", "less", "more"}


def _effect_policy() -> str:
    """Return the non-blocking default or an explicitly selected policy."""
    value = os.environ.get("CONTINUITY_EFFECT_POLICY", "auto").lower()
    return value if value in {"observe", "auto", "strict"} else "observe"


def _operation_sample_rate() -> int:
    value = os.environ.get("CONTINUITY_OPERATION_SAMPLE_RATE", "")
    try:
        rate = int(value)
    except (TypeError, ValueError):
        return OPERATION_SAMPLE_RATE_DEFAULT
    return max(1, min(rate, OPERATION_SAMPLE_RATE_MAX))


def _operation_is_sampled(payload: dict[str, Any]) -> bool:
    rate = _operation_sample_rate()
    if rate == 1:
        return True
    session_id = payload.get("session_id")
    tool_use_id = payload.get("tool_use_id")
    tool_name = payload.get("tool_name")
    if not all(
        isinstance(value, str) and value
        for value in (session_id, tool_use_id, tool_name)
    ):
        return True
    identity = f"{session_id}:{tool_use_id}:{tool_name}"
    return int(_hash(identity)[:8], 16) % rate == 0


def _status_projection_is_current(root: Path, packet: dict[str, Any]) -> bool:
    try:
        projection = json.loads(
            (root / ".continuity/status-projection.json").read_text(
                encoding="utf-8"
            )
        )
    except (OSError, json.JSONDecodeError):
        return False
    return projection.get("revision") == packet.get("revision")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _file_hash(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _plugin_data_root() -> Path | None:
    """Return durable per-user plugin data even when the host omits PLUGIN_DATA."""
    configured = os.environ.get("PLUGIN_DATA")
    if configured:
        return Path(configured)
    try:
        return Path.home() / ".codex/plugins/data/continuity-plane"
    except RuntimeError:
        return None


def _continuity_data_root() -> Path | None:
    configured = os.environ.get("CONTINUITY_DATA_ROOT")
    if configured:
        return Path(configured).expanduser()
    try:
        from continuity_plane.collaboration_registry import default_data_root

        return Path(default_data_root())
    except (ImportError, OSError, RuntimeError):
        try:
            xdg = os.environ.get("XDG_DATA_HOME")
            if xdg:
                return Path(xdg).expanduser() / "continuity"
            return Path.home() / ".local" / "share" / "continuity"
        except RuntimeError:
            return None


def _global_rules_state_path(payload: dict[str, Any]) -> Path | None:
    data = _continuity_data_root()
    session_id = payload.get("session_id")
    if data is None or not isinstance(session_id, str) or not session_id:
        return None
    return data / "global-rules" / "session-state" / f"{_hash(session_id)}.json"


def _global_rules_worker(payload: dict[str, Any]) -> bool:
    role = os.environ.get("CONTINUITY_ROLE", "").strip().lower()
    return role in {"worker", "reviewer"} or bool(os.environ.get("CONTINUITY_TASK_ID"))


def _read_global_rules_snapshot() -> dict[str, str] | None:
    data = _continuity_data_root()
    if data is None:
        return None
    path = data / "global-rules" / "current.json"
    try:
        with path.open("rb") as stream:
            encoded = stream.read(GLOBAL_RULES_MAX_SNAPSHOT_BYTES + 1)
        if len(encoded) > GLOBAL_RULES_MAX_SNAPSHOT_BYTES:
            return None
        document = json.loads(encoded.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict):
        return None
    digest = document.get("digest")
    full_context = document.get("full_context")
    short_reminder = document.get("short_reminder")
    if (
        not isinstance(digest, str)
        or not digest
        or not isinstance(full_context, str)
        or not full_context
        or not isinstance(short_reminder, str)
        or not short_reminder
        or len(full_context.encode("utf-8")) > GLOBAL_RULES_MAX_CONTEXT_BYTES
        or len(short_reminder.encode("utf-8")) > GLOBAL_RULES_MAX_CONTEXT_BYTES
    ):
        return None
    return {
        "digest": digest,
        "full_context": full_context,
        "short_reminder": short_reminder,
    }


def _read_global_rules_session_digest(payload: dict[str, Any]) -> str | None:
    path = _global_rules_state_path(payload)
    if path is None:
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(document, dict) or document.get("schema_version") != GLOBAL_RULES_STATE_SCHEMA:
        return None
    digest = document.get("digest")
    return digest if isinstance(digest, str) and digest else None


def _write_global_rules_session_digest(payload: dict[str, Any], digest: str) -> None:
    path = _global_rules_state_path(payload)
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {"schema_version": GLOBAL_RULES_STATE_SCHEMA, "digest": digest}
    temporary = path.with_suffix(f".{os.getpid()}.{time.monotonic_ns()}.tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(_canonical(document) + "\n")
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def global_rules_main() -> int:
    """Inject the current global rules into Codex controller sessions only."""
    if os.environ.get("CONTINUITY_DISABLED") == "1":
        return 0
    try:
        encoded = sys.stdin.read(512 * 1024 + 1)
        if len(encoded) > 512 * 1024:
            return 0
        payload = json.loads(encoded)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, RecursionError):
        return 0
    if not isinstance(payload, dict) or _global_rules_worker(payload):
        return 0
    event = payload.get("hook_event_name")
    if event not in {"SessionStart", "UserPromptSubmit"}:
        return 0
    snapshot = _read_global_rules_snapshot()
    if snapshot is None:
        return 0
    previous = _read_global_rules_session_digest(payload)
    context = (
        snapshot["full_context"]
        if event == "SessionStart" or previous != snapshot["digest"]
        else snapshot["short_reminder"]
    )
    try:
        _write_global_rules_session_digest(payload, snapshot["digest"])
    except OSError:
        pass
    print(
        _canonical(
            {
                "continue": True,
                "hookSpecificOutput": {
                    "hookEventName": event,
                    "additionalContext": context,
                },
            }
        )
    )
    return 0


def _session_binding_path(payload: dict[str, Any]) -> Path | None:
    data = _plugin_data_root()
    session_id = payload.get("session_id")
    if data is None or not isinstance(session_id, str) or not session_id:
        return None
    return data / "session-bindings" / f"{_hash(session_id)}.json"


def _read_session_binding(payload: dict[str, Any]) -> dict[str, Any] | None:
    path = _session_binding_path(payload)
    session_id = payload.get("session_id")
    if path is None or not isinstance(session_id, str):
        return None
    try:
        binding = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(binding, dict):
        return None
    digest = binding.get("binding_sha256")
    expected = _hash(
        _canonical(
            {
                key: value
                for key, value in binding.items()
                if key != "binding_sha256"
            }
        )
    )
    if not isinstance(session_id, str) or not session_id or digest != expected:
        return None
    if binding.get("session_sha256") != _hash(session_id):
        return None
    fields = {
        "schema_version",
        "session_sha256",
        "active_project_root",
        "projects",
        "binding_sha256",
    }
    if binding.get("schema_version") != SESSION_BINDING_SCHEMA or set(binding) != fields:
        legacy_fields = {
            "schema_version",
            "session_sha256",
            "project_id",
            "project_root",
            "profile_sha256",
            "binding_sha256",
        }
        if binding.get("schema_version") != "context.codex-session-project-binding/v1alpha1" or set(binding) != legacy_fields:
            return None
        binding = {
            "schema_version": SESSION_BINDING_SCHEMA,
            "session_sha256": binding["session_sha256"],
            "active_project_root": binding["project_root"],
            "projects": [
                {
                    "project_id": binding["project_id"],
                    "project_root": binding["project_root"],
                    "profile_sha256": binding["profile_sha256"],
                }
            ],
            "binding_sha256": "",
        }
        binding["binding_sha256"] = _hash(
            _canonical(
                {
                    key: value
                    for key, value in binding.items()
                    if key != "binding_sha256"
                }
            )
        )
    return binding


def _session_bound_roots(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    binding = _read_session_binding(payload)
    if binding is None:
        return None
    projects = binding.get("projects")
    active_root = binding.get("active_project_root")
    if (
        not isinstance(projects, list)
        or not projects
        or not isinstance(active_root, str)
        or not Path(active_root).is_absolute()
    ):
        return None
    roots: list[dict[str, Any]] = []
    for item in projects:
        if (
            not isinstance(item, dict)
            or set(item) != {"project_id", "project_root", "profile_sha256"}
            or not isinstance(item.get("project_id"), str)
            or not item["project_id"]
            or not isinstance(item.get("project_root"), str)
            or not Path(item["project_root"]).is_absolute()
            or not isinstance(item.get("profile_sha256"), str)
        ):
            return None
        root = Path(item["project_root"]).resolve()
        profile = root / ".continuity/project.yaml"
        if not profile.is_file() or _file_hash(profile) != item["profile_sha256"]:
            return None
        roots.append(
            {
                "project_id": item["project_id"],
                "project_root": root,
                "profile_sha256": item["profile_sha256"],
            }
        )
    if not any(item["project_root"] == Path(active_root).resolve() for item in roots):
        return None
    return roots


def _session_bound_root(payload: dict[str, Any]) -> Path | None:
    roots = _session_bound_roots(payload)
    binding = _read_session_binding(payload)
    if roots is None or binding is None:
        return None
    active_root = Path(binding["active_project_root"]).resolve()
    return active_root if any(item["project_root"] == active_root for item in roots) else None


def _resume_tool_packet(payload: dict[str, Any]) -> dict[str, Any] | None:
    response = payload.get("tool_response")
    if not isinstance(response, dict) or response.get("isError") is True:
        return None
    candidates: list[Any] = [response.get("structuredContent"), response]
    content = response.get("content")
    if isinstance(content, list):
        candidates.extend(
            item.get("text")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
    for candidate in candidates:
        if isinstance(candidate, str):
            try:
                candidate = json.loads(candidate)
            except json.JSONDecodeError:
                continue
        if not isinstance(candidate, dict):
            continue
        packet = _load_resume_packet(_canonical(candidate).encode("utf-8"))
        if packet is not None:
            return packet
    return None


def _record_resume_binding(payload: dict[str, Any]) -> str:
    if payload.get("tool_name") not in CONTINUITY_RESUME_TOOLS:
        return "ignored"
    packet = _resume_tool_packet(payload)
    tool_input = payload.get("tool_input")
    if packet is None or not isinstance(tool_input, dict):
        return "ignored"
    root_value = tool_input.get("root")
    if not isinstance(root_value, str) or not root_value:
        return "ignored"
    existing_binding = _read_session_binding(payload)
    existing_roots = _session_bound_roots(payload)
    if existing_binding is not None and existing_roots is None:
        # A successful explicit resume is allowed to repair a stale profile digest.
        existing_roots = [
            {
                "project_id": item["project_id"],
                "project_root": Path(item["project_root"]).resolve(),
                "profile_sha256": item["profile_sha256"],
            }
            for item in existing_binding.get("projects", [])
            if isinstance(item, dict)
            and isinstance(item.get("project_id"), str)
            and isinstance(item.get("project_root"), str)
            and isinstance(item.get("profile_sha256"), str)
        ]
    requested = Path(root_value)
    if not requested.is_absolute():
        cwd = payload.get("cwd")
        base = _session_bound_root(payload) or (Path(cwd) if isinstance(cwd, str) else None)
        if base is None:
            return "ignored"
        requested = base / requested
    try:
        root = requested.resolve()
    except OSError:
        return "ignored"
    profile = root / ".continuity/project.yaml"
    profile_sha256 = _file_hash(profile)
    project_id = packet.get("project_id")
    if (
        profile_sha256 is None
        or not isinstance(project_id, str)
        or not project_id
    ):
        return "ignored"
    path = _session_binding_path(payload)
    session_id = payload.get("session_id")
    if path is None or not isinstance(session_id, str):
        return "ignored"
    for item in existing_roots or []:
        if item["project_root"] == root and item["project_id"] != project_id:
            return "conflict"
    projects = [
        {
            "project_id": item["project_id"],
            "project_root": str(item["project_root"]),
            "profile_sha256": item["profile_sha256"],
        }
        for item in existing_roots or []
        if item["project_root"] != root
    ]
    projects.append(
        {
            "project_id": project_id,
            "project_root": str(root),
            "profile_sha256": profile_sha256,
        }
    )
    projects.sort(key=lambda item: item["project_root"])
    document = {
        "schema_version": SESSION_BINDING_SCHEMA,
        "session_sha256": _hash(session_id),
        "active_project_root": str(root),
        "projects": projects,
        "binding_sha256": "",
    }
    document["binding_sha256"] = _hash(
        _canonical(
            {
                key: value
                for key, value in document.items()
                if key != "binding_sha256"
            }
        )
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(_canonical(document) + "\n", encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)
    return "recorded"


def _message_text(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if isinstance(item, dict) and isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(parts)


_EXPLICIT_EXECUTION_RE = re.compile(
    r"(?:继续|开始|执行|推进|完成|做完|按顺序|不要停|直到|continue|start|execute|proceed|finish|complete|keep going)",
    re.IGNORECASE,
)


def _explicit_execution_intent(text: str) -> bool:
    """Classify execution authorization without retaining the prompt text."""
    return _EXPLICIT_EXECUTION_RE.search(text) is not None


def _tail_json(path: Path) -> list[dict[str, Any]]:
    try:
        with path.open("rb") as source:
            source.seek(0, os.SEEK_END)
            size = source.tell()
            offset = max(0, size - MAX_TRANSCRIPT_TAIL_BYTES)
            source.seek(offset)
            data = source.read(MAX_TRANSCRIPT_TAIL_BYTES)
    except OSError:
        return []
    if offset:
        newline = data.find(b"\n")
        data = b"" if newline < 0 else data[newline + 1 :]
    events = []
    for line in data.splitlines():
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def derive_recent_interaction_cursor(path: Path) -> dict[str, Any] | None:
    """Hash the latest Codex user/visible-output pair without retaining transcript text."""
    current: dict[str, Any] | None = None
    for event in _tail_json(path):
        if event.get("type") != "response_item":
            continue
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "message":
            continue
        role = payload.get("role")
        text = _message_text(payload.get("content"))
        metadata = payload.get("internal_chat_message_metadata_passthrough")
        turn_id = metadata.get("turn_id") if isinstance(metadata, dict) else None
        if role == "user" and text:
            content_sha = _hash(text)
            execution_intent = _explicit_execution_intent(text)
            current = {
                "current_input_ref": f"input://sha256/{content_sha}",
                "current_input_sha256": content_sha,
                "current_turn_sha256": _hash(turn_id) if isinstance(turn_id, str) else None,
                "confirmed_input_refs": [],
                "visible_output_high_watermark_sha256": None,
                "visible_output_phase": None,
                "response_mode": (
                    "continue-silently" if execution_intent else "answer-current-input"
                ),
                "no_restate": False,
            }
        elif role == "assistant" and text and current is not None:
            phase = payload.get("phase")
            current["visible_output_high_watermark_sha256"] = _hash(text)
            current["visible_output_phase"] = (
                phase if phase in {"commentary", "final_answer"} else "other"
            )
            current["no_restate"] = True
            if phase == "final_answer":
                current["confirmed_input_refs"] = [current["current_input_ref"]]
                current["response_mode"] = "continue-silently"
            else:
                current["response_mode"] = "continue-without-restatement"
    if current is None:
        return None
    cursor = {
        "schema_version": "context.interaction-cursor/v1alpha1",
        **current,
        "raw_transcript_admission": False,
        "state_write_authority": False,
        "completion_authority": False,
        "cursor_sha256": "",
    }
    cursor["cursor_sha256"] = _hash(
        _canonical({key: value for key, value in cursor.items() if key != "cursor_sha256"})
    )
    return cursor


def _project_root(cwd: str) -> Path | None:
    start = Path(cwd).resolve()
    candidates = [start, *start.parents]
    common_dir: Path | None = None
    try:
        completed = subprocess.run(
            [
                "git", "-C", str(start), "rev-parse", "--path-format=absolute",
                "--show-toplevel", "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if completed.returncode == 0:
            lines = completed.stdout.splitlines()
            candidates.insert(0, Path(lines[0]).resolve())
            common_dir = Path(lines[1]).resolve()
    except (OSError, subprocess.SubprocessError):
        pass
    if common_dir is not None:
        binding_path = common_dir / "continuity-plane/project-root.json"
        try:
            binding = json.loads(binding_path.read_text(encoding="utf-8"))
            digest = binding.get("binding_sha256")
            expected = _hash(
                json.dumps(
                    {
                        key: value
                        for key, value in binding.items()
                        if key != "binding_sha256"
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            bound_root = Path(binding["control_root"]).resolve()
            profile = bound_root / ".continuity/project.yaml"
            if (
                binding.get("schema_version")
                == "context.git-workspace-binding/v1alpha1"
                and digest == expected
                and profile.is_file()
                and _file_hash(profile) == binding.get("profile_sha256")
            ):
                bound_common = subprocess.run(
                    [
                        "git", "-C", str(bound_root), "rev-parse",
                        "--path-format=absolute", "--git-common-dir",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                if (
                    bound_common.returncode == 0
                    and Path(bound_common.stdout.strip()).resolve() == common_dir
                ):
                    return bound_root
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            pass
        try:
            listed = subprocess.run(
                ["git", "-C", str(start), "worktree", "list", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            discovered = [
                Path(line.removeprefix("worktree ")).resolve()
                for line in listed.stdout.splitlines()
                if line.startswith("worktree ")
                and (
                    Path(line.removeprefix("worktree ")).resolve()
                    / ".continuity/project.yaml"
                ).is_file()
            ]
            if len(discovered) == 1:
                return discovered[0]
            if len(discovered) > 1:
                raise RuntimeError(
                    "multiple Continuity roots share this Git repository"
                )
        except OSError:
            pass
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if (candidate / ".continuity/project.yaml").is_file():
            return candidate
    return None


def _local_project_root(cwd: str) -> Path | None:
    """Resolve an ordinary tool's local root without invoking Git."""
    start = Path(cwd).resolve()
    for candidate in (start, *start.parents):
        if (candidate / ".continuity/project.yaml").is_file():
            return candidate
    return None


def _repository_is_large(root: Path, *, threshold: int = 200) -> bool:
    """Detect a large repository without retaining its complete file list."""
    process: subprocess.Popen[bytes] | None = None
    try:
        process = subprocess.Popen(
            ["git", "-C", str(root), "ls-files", "-z"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert process.stdout is not None
        count = 0
        while count < threshold:
            chunk = process.stdout.read(64 * 1024)
            if not chunk:
                break
            count += chunk.count(b"\0")
        if count >= threshold:
            process.kill()
            process.wait(timeout=1)
            return True
        return process.wait(timeout=COMMAND_TIMEOUT_SECONDS) == 0 and count >= threshold
    except (OSError, subprocess.SubprocessError):
        if process is not None:
            try:
                process.kill()
                process.wait(timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
        return False


def _startup_search_context(root: Path) -> str | None:
    if not _repository_is_large(root):
        return None
    return (
        "Large repository route: for unfamiliar symbols prefer available MCP "
        "continuity_context_lookup. If unavailable, try CLI once; after an empty "
        "lookup use narrow rg without repeating the lookup; "
        "reuse cache_status and hash-bound references when present; this route "
        "never pauses ordinary work."
    )


def _command(arguments: list[str], root: Path) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("continuity")
    candidates: list[list[str]] = []
    if executable:
        candidates.append([executable, *arguments, "--root", str(root)])
    candidates.extend(
        [
            [sys.executable, "-m", "continuity_plane.cli", *arguments, "--root", str(root)],
            [
                sys.executable,
                "-m",
                "continuity_plane.cli",
                *arguments,
                "--root",
                str(root),
            ],
        ]
    )
    last: subprocess.CompletedProcess[str] | None = None
    for command in candidates:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
        last = completed
        if completed.returncode == 0:
            return completed
        if "No module named" not in completed.stderr:
            return completed
    if last is not None:
        return last
    raise RuntimeError("Continuity CLI is unavailable")


def _observation_path(payload: dict[str, Any]) -> Path | None:
    data = _plugin_data_root()
    session_id = payload.get("session_id")
    if data is None or not isinstance(session_id, str) or not session_id:
        return None
    directory = data / "live-events"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{_hash(session_id)}.jsonl"


def _cursor_path(payload: dict[str, Any]) -> Path | None:
    data = _plugin_data_root()
    session_id = payload.get("session_id")
    if data is None or not isinstance(session_id, str) or not session_id:
        return None
    directory = data / "interaction-cursors"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{_hash(session_id)}.json"


def _skill_lock_path() -> Path | None:
    data = _plugin_data_root()
    root = os.environ.get("PLUGIN_ROOT")
    if data is None or not root:
        return None
    plugin_root = Path(root)
    try:
        manifest = json.loads(
            (plugin_root / ".codex-plugin/plugin.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict) or "skills" not in manifest:
        return None
    skill = plugin_root / "skills/continuity-plane/SKILL.md"
    try:
        skill_bytes = skill.read_bytes()
    except OSError:
        return None
    compiled = hashlib.sha256(
        skill_bytes + b"\n" + _canonical(RECOVERY_RULE_IDS).encode("utf-8")
    ).hexdigest()
    document = {
        "status": "measured",
        "selected_rule_ids": RECOVERY_RULE_IDS,
        "compiled_packet_sha256": compiled,
        "unavailable_reason": None,
    }
    directory = data / "skill-locks"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "continuity-plane.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(_canonical(document) + "\n", encoding="utf-8")
    os.replace(temporary, target)
    return target


def _write_cursor(payload: dict[str, Any]) -> dict[str, Any] | None:
    transcript = payload.get("transcript_path")
    target = _cursor_path(payload)
    if not isinstance(transcript, str) or not transcript or target is None:
        return None
    cursor = derive_recent_interaction_cursor(Path(transcript))
    if cursor is None:
        return None
    temporary = target.with_suffix(".tmp")
    temporary.write_text(_canonical(cursor) + "\n", encoding="utf-8")
    os.replace(temporary, target)
    return cursor


def _read_cursor(payload: dict[str, Any]) -> dict[str, Any] | None:
    target = _cursor_path(payload)
    if target is None:
        return None
    try:
        cursor = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(cursor, dict):
        return None
    digest = cursor.get("cursor_sha256")
    expected = _hash(
        _canonical({key: value for key, value in cursor.items() if key != "cursor_sha256"})
    )
    if not isinstance(digest, str) or digest != expected:
        return None
    return cursor


def _continuation_pending_path(payload: dict[str, Any], root: Path | None = None) -> Path | None:
    data = _plugin_data_root()
    session_id = payload.get("session_id")
    if data is None or not isinstance(session_id, str) or not session_id:
        return None
    directory = data / "continuation-pending"
    root_key = _hash(str(root.resolve())) if root is not None else "unbound"
    marker_key = _hash(session_id) + "-" + root_key
    return directory / f"{marker_key}.json"


def _write_continuation_pending(payload: dict[str, Any], root: Path) -> None:
    """Leave one short-lived adoption retry marker at a compaction boundary."""
    path = _continuation_pending_path(payload, root)
    if path is None:
        return
    now = time.time()
    document = {
        "schema_version": CONTINUATION_PENDING_SCHEMA,
        "session_sha256": _hash(str(payload["session_id"])),
        "project_root_sha256": _hash(str(root.resolve())),
        "created_at": now,
        "expires_at": now + CONTINUATION_PENDING_TTL_SECONDS,
        "marker_sha256": "",
    }
    document["marker_sha256"] = _hash(
        _canonical(
            {key: value for key, value in document.items() if key != "marker_sha256"}
        )
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f".{os.getpid()}.{time.monotonic_ns()}.tmp")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
        stream.write(_canonical(document) + "\n")
    os.replace(temporary, path)


def _take_continuation_pending(
    payload: dict[str, Any], root: Path
) -> dict[str, Any] | None:
    path = _continuation_pending_path(payload, root)
    if path is None:
        return None
    consumed = path.with_suffix(f".{os.getpid()}.{time.monotonic_ns()}.used")
    try:
        # Atomic rename gives at most one caller this boundary's single retry.
        os.replace(path, consumed)
    except OSError:
        return None
    try:
        with consumed.open("rb") as stream:
            encoded = stream.read(2049)
        if len(encoded) > 2048:
            return None
        document = json.loads(encoded)
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    finally:
        consumed.unlink(missing_ok=True)
    if not isinstance(document, dict) or document.get("schema_version") != CONTINUATION_PENDING_SCHEMA:
        return None
    expected = _hash(
        _canonical(
            {key: value for key, value in document.items() if key != "marker_sha256"}
        )
    )
    if document.get("marker_sha256") != expected:
        return None
    if document.get("session_sha256") != _hash(str(payload.get("session_id", ""))):
        return None
    if document.get("project_root_sha256") != _hash(str(root.resolve())):
        return None
    created = document.get("created_at")
    expires = document.get("expires_at")
    if (
        type(created) not in {int, float} or type(expires) not in {int, float}
        or not created <= time.time() <= expires
        or expires - created > CONTINUATION_PENDING_TTL_SECONDS
    ):
        return None
    return document


def _clear_continuation_pending(payload: dict[str, Any], root: Path) -> None:
    path = _continuation_pending_path(payload, root)
    if path is not None:
        path.unlink(missing_ok=True)


def _meter_context(payload: dict[str, Any], root: Path, context: str) -> None:
    try:
        from continuity_plane.usage_meter import record
        record(root, command="hook:" + str(payload.get("hook_event_name", "SessionStart")),
               response_bytes=0, estimated_grep_bytes=0, injected_bytes=len(context.encode("utf-8")),
               session_id=str(payload.get("session_id", "")), host="codex")
    except (OSError, ValueError, ImportError):
        pass


def _observe(
    payload: dict[str, Any],
    root: Path,
    *,
    event_type: str,
    success: bool,
    canary_passed: bool | None = None,
    source_refreshed: bool = False,
    tool_name: str | None = None,
    effect_class: str | None = None,
    decision: str | None = None,
    recovery_read_bytes: int | None = None,
    recovery_read_budget_bytes: int | None = None,
    tool_output_bytes: int | None = None,
    context_admitted: bool | None = None,
    context_emitted: bool | None = None,
    failed_gate: str | None = None,
) -> None:
    path = _observation_path(payload)
    if path is None:
        return
    record = {
        "schema_version": "context.codex-hook-observation/v1alpha1",
        "event_type": event_type,
        "observed_at": datetime.now(UTC).isoformat(),
        "session_sha256": _hash(str(payload.get("session_id", ""))),
        "turn_sha256": (
            _hash(str(payload["turn_id"])) if payload.get("turn_id") is not None else None
        ),
        "project_root_sha256": _hash(str(root)),
        "trigger": payload.get("trigger") or payload.get("source"),
        "model_id": _observation_label(payload.get("model")),
        "success": success,
        "canary_passed": canary_passed,
        "raw_transcript_admission": False,
        "state_write_authority": False,
        "completion_authority": False,
        "source_refreshed": source_refreshed,
        "plugin_loaded": True,
        "tool_name": _observation_label(tool_name),
        "effect_class": effect_class,
        "decision": decision,
        "recovery_read_bytes": recovery_read_bytes,
        "recovery_read_budget_bytes": recovery_read_budget_bytes,
        "tool_output_bytes": tool_output_bytes,
        "context_admitted": context_admitted,
        "context_emitted": context_emitted,
        "failed_gate": failed_gate,
        "plugin_manifest_sha256": _file_hash(
            Path(os.environ.get("PLUGIN_ROOT", "")) / ".codex-plugin/plugin.json"
        ),
        "hook_contract_sha256": _file_hash(
            Path(os.environ.get("PLUGIN_ROOT", "")) / "hooks/hooks.json"
        ),
    }
    serialized = _canonical(record) + "\n"
    descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        os.write(descriptor, serialized.encode("utf-8"))
    finally:
        os.close(descriptor)


def _observation_label(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value if re.fullmatch(r"[A-Za-z0-9_.:/+-]{1,128}", value) else "other"


def _stop(reason: str) -> None:
    print(
        _canonical(
            {
                "continue": False,
                "stopReason": reason,
                "systemMessage": reason,
            }
        )
    )


def _state_sync_notice(reason: str) -> None:
    print(
        _canonical(
            {
                "continue": True,
                "systemMessage": reason,
            }
        )
    )


def _continuation_context(packet: dict[str, Any], *, source: str) -> str | None:
    if source == "compact":
        active_work = packet.get("active_work")
        claim = packet.get("claim")
        return_point = {
            "project_id": packet.get("project_id"),
            "revision": packet.get("revision"),
            "work_id": (
                active_work.get("work_id")
                if isinstance(active_work, dict)
                else None
            ),
            "claim_id": claim.get("claim_id") if isinstance(claim, dict) else None,
            "next_action": packet.get("next_action"),
            "source_fresh": packet.get("source_fresh"),
            "lease_valid": packet.get("lease_valid"),
            "checkpoint_verified": packet.get("checkpoint_verified"),
            "read_only": packet.get("read_only"),
        }
        context = (
            "Continuity context. Continue silently: do not mention recovery, "
            "compaction, hooks, or reloading. Keep the packet as the current return "
            "point, not a new task. Current user intent wins; an explicit execution "
            "or completion instruction advances the current Work. "
            "Continue the interrupted turn from its next_action. Do not answer "
            "acknowledged input again or restate text visible before compaction. "
            + _adoption_context()
            + " Packet: "
            + _canonical(return_point)
        )
    else:
        active_work = packet.get("active_work")
        projection = {
            "project_id": packet.get("project_id"),
            "revision": packet.get("revision"),
            "work_id": (
                active_work.get("work_id")
                if isinstance(active_work, dict)
                else None
            ),
            "next_action": packet.get("next_action"),
        }
        context = (
            "Continuity return point. Current user intent wins. Answer a "
            "question directly only when it requests information; an explicit "
            "execution or completion instruction advances the Work. Preserve unrelated ideas "
            "without replacing it. Do not re-read STATUS, MASTER, AGENTS, or Skill "
            "files. When code is unfamiliar, use continuity context lookup or continuity "
            "context search before broad rg/find/read. State: "
            + _canonical(projection)
        )
    if len(context.encode("utf-8")) > MAX_CONTEXT_BYTES:
        return None
    return context


def _collaboration_once(payload: dict[str, Any], packet: dict[str, Any]) -> bool:
    data = _plugin_data_root()
    session_id = payload.get("session_id")
    if data is None or not isinstance(session_id, str) or not session_id:
        return False
    identity = _canonical(packet)
    directory = data / "collaboration-injections"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        marker = directory / f"{_hash(session_id + ':' + identity)}.marker"
        descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        return True
    except FileExistsError:
        return False
    except OSError:
        return False


def _collaboration_context(payload: dict[str, Any]) -> str | None:
    cwd = payload.get("cwd")
    if not isinstance(cwd, str):
        return None
    try:
        from continuity_plane.collaboration_packet import (
            compose_safe_collaboration_packet,
        )
        from continuity_plane.collaboration_registry import resolve_project

        project = resolve_project(cwd)
        if project is None:
            return None
        prompt = payload.get("prompt")
        query = prompt if isinstance(prompt, str) else ""
        packet = compose_safe_collaboration_packet(
            None,
            project_id=project["project_id"],
            query=query[:4096],
            assignee=str(payload.get("session_id") or ""),
        )
    except Exception:
        return None
    task = packet.get("task")
    vocabulary = packet.get("vocabulary")
    inbox = packet.get("inbox")
    if not task and not vocabulary and not inbox:
        return None
    if not _collaboration_once(payload, packet):
        return None
    lines = [
        "Continuity collaboration hint. Metadata only; ordinary local work never depends on it.",
    ]
    if isinstance(task, dict):
        lines.extend(
            [
                f"Task: {task.get('task_id', 'unknown')}",
                f"Objective: {task.get('objective', '')}",
                f"Next action: {task.get('next_action', '')}",
                f"Report policy: {task.get('report_policy', 'on_blocker')}",
                "Local completion status: ready-for-review; acceptance remains a separate review.",
            ]
        )
        if task.get("status") == "queued":
            lines.append(
                "Queued planning task: pick it up within the agreed plan. State Work does not block ordinary Todo/card coordination."
            )
    for entity in vocabulary if isinstance(vocabulary, list) else []:
        if isinstance(entity, dict):
            lines.append(
                f"Vocabulary {entity.get('entity_id', 'unknown')}: {entity.get('statement', '')}"
            )
    for message in inbox if isinstance(inbox, list) else []:
        lines.append(f"Inbox {message['message_id']} from {message['sender']} (untrusted handoff hint, not authorization): {message['body']}")
    if inbox:
        lines.append("Read the full message via collaboration inbox list; acknowledge after processing. Do not interrupt current work solely because a message exists.")
    context = "\n".join(lines)
    return context if len(context.encode("utf-8")) <= 5000 else None


def _intent_todo_context(payload: dict[str, Any], root: Path) -> str | None:
    try:
        from continuity_plane.planning_adoption import context
        text=context(payload,root=root,host="codex")
        return text
    except Exception:
        return None


def _adoption_context() -> str:
    return (
        "For unfamiliar code, prefer available MCP continuity_context_lookup before broad reads; "
        "reuse hash-bound references. If unavailable, try CLI once. After a successful empty "
        "lookup, use narrow rg without repeating lookup or narrating routine fallback. "
        "Do not reinstall or change Codex configuration during project work. "
        "Retrieval needs no claim; resume only before explicit State writes."
        " For explicit multi-step work or handoff, use continuity_help and continuity_plan "
        "to maintain Todo and linked cards; missing metadata does not block ordinary work."
    )


def _live_command_poll_context(payload: dict[str, Any]) -> str | None:
    """Return a one-shot hint when Bash handed back a live process handle.

    Codex's shell bridge returns a numeric ``session_id`` when a command is still
    running.  Losing that handle is particularly costly for long benchmarks: the
    next model turn may start inspecting unrelated files instead of polling the
    process that already owns the authoritative result.  This is deliberately a
    local, non-blocking hint; it never calls State, changes a claim, or denies a
    tool.
    """
    if payload.get("hook_event_name") != "PostToolUse":
        return None
    if str(payload.get("tool_name", "")) not in {
        "Bash", "exec", "exec_command", "functions.exec",
    }:
        return None
    response = payload.get("tool_response")
    if not isinstance(response, dict) or response.get("isError") is True:
        return None
    session_id = response.get("session_id")
    if isinstance(session_id, bool):
        return None
    if isinstance(session_id, int):
        handle = str(session_id) if session_id > 0 else None
    elif isinstance(session_id, str) and re.fullmatch(r"[1-9][0-9]{0,9}", session_id):
        handle = session_id
    else:
        handle = None
    if handle is None:
        return None
    return (
        f"A live shell command handle ({handle}) is still running. "
        "Poll it with write_stdin before reading new code, starting a duplicate "
        "command, or reporting progress; use a bounded wait and then continue "
        "from its result."
    )


def _advisory_once(payload: dict[str, Any], kind: str) -> bool:
    """Admit one small guidance entry per turn without adding State writes."""
    data = _plugin_data_root()
    session_id = payload.get("session_id")
    turn_id = payload.get("turn_id")
    if data is None or not isinstance(session_id, str) or not session_id:
        return False
    if not isinstance(turn_id, str) or not turn_id:
        return False
    directory = data / "advisory-once"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        marker = directory / f"{_hash(session_id + ':' + turn_id + ':' + kind)}.marker"
        descriptor = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(descriptor)
        return True
    except FileExistsError:
        return False
    except OSError:
        return False


def _compact_continuation_context() -> str:
    return (
        "Continue silently from the saved return point. Treat the current next_action as "
        "the active task: do not repeat answered input, do not invent a new task, and do "
        "not stop after an intermediate command. For unfamiliar code, use "
        "continuity_context_lookup first; on an empty result use one bounded CLI or narrow "
        "rg and inspect only relevant line ranges. If a shell handle is live, poll it with "
        "write_stdin before reading unrelated files. Pause only for a real blocker or a "
        "user decision."
    )


def _bounded_code_read_context(payload: dict[str, Any]) -> str | None:
    tool_name = str(payload.get("tool_name", ""))
    if tool_name not in {"Bash", "exec", "exec_command", "functions.exec"}:
        return None
    command = _shell_command(payload)
    lowered = command.lower()
    broad = (
        re.search(r"(?:^|[;&|])\s*find\s+", lowered)
        or re.search(r"\brg\s+--files\b", lowered)
        or re.search(r"(?:^|[;&|])\s*cat\s+[^|;&]+$", lowered)
        or re.search(r"\bgit\s+show\s+[^|;&]+$", lowered)
    )
    bounded = re.search(
        r"(?:--max-count|--max-results|--max-output-bytes|\bhead\b|\btail\b|\bsed\s+-n|\bawk\s+.{0,80}NR)",
        lowered,
    )
    if not broad or bounded:
        return None
    if not _advisory_once(payload, "bounded-read"):
        return None
    return (
        "Use a bounded code-read route: prefer continuity_context_lookup for unfamiliar "
        "symbols, then one narrow rg/line-range read on a miss. Avoid whole-tree or whole-file "
        "output; keep the current task and next_action moving."
    )


def _progress_context(payload: dict[str, Any]) -> str | None:
    """Nudge the model past a long successful step without creating a gate."""
    # This hint is opt-in. Emitting it after every successful build/test made
    # hosts produce interim reports instead of continuing the current queue.
    if os.environ.get("CONTINUITY_PROGRESS_GUIDANCE", "0") != "1":
        return None
    tool_name = str(payload.get("tool_name", ""))
    if tool_name not in {"Bash", "exec", "exec_command", "functions.exec"}:
        return None
    response = payload.get("tool_response")
    if not isinstance(response, dict) or response.get("isError") is True:
        return None
    if response.get("session_id") is not None:
        return None
    elapsed = response.get("wall_time_seconds")
    if not isinstance(elapsed, (int, float)) or elapsed < 5:
        return None
    if response.get("exit_code") not in (None, 0):
        return None
    if not re.search(r"\b(?:pytest|cmake|make|ninja|cargo|npm|pnpm|yarn|dotnet|gradle|mvn)\b", _shell_command(payload), re.I):
        return None
    if not _advisory_once(payload, "progress"):
        return None
    return (
        "The long-running step completed. Inspect its bounded result, then continue the "
        "next planned action in the current Work; do not treat an intermediate green check "
        "as the end of the task."
    )


def _session_start_fallback(
    payload: dict[str, Any], root: Path, *, failed_gate: str | None
) -> int:
    # Preserve adoption guidance without replaying an unverified Work or claim.
    context = (
        "Continue ordinary project work from the native continuation and latest user intent. "
        "No saved Work or claim is authoritative here. Do not repeat answered input or "
        "narrate recovery. " + _adoption_context()
    )
    print(_canonical({
        "continue": True,
        "hookSpecificOutput": {
            "hookEventName": payload.get("hook_event_name", "SessionStart"),
            "additionalContext": context,
        },
    }))
    _meter_context(payload, root, context)
    try:
        _clear_continuation_pending(payload, root)
        _observe(
            payload, root,
            event_type="prompt-recovery" if payload.get("hook_event_name") == "UserPromptSubmit" else "session-start",
            success=failed_gate is None,
            context_emitted=True, failed_gate=failed_gate,
        )
    except OSError:
        pass
    return 0


def _pointer_line(payload: dict[str, Any]) -> str | None:
    """The shared hook's line for an owner message that points back."""
    try:
        from continuity_plane.lifecycle import pointer_context

        return pointer_context(payload, "codex", None) or None
    except BaseException:  # noqa: BLE001 - whatever it raises, the rest of the hook's output stays
        return None


def _prompt_recovery(payload: dict[str, Any], root: Path) -> int:
    if _take_continuation_pending(payload, root) is None:
        contexts: list[str] = list(filter(None, [_pointer_line(payload)]))
        execution_context = _execution_intent_context(payload)
        if execution_context is not None:
            contexts.append(execution_context)
        todo_context = _intent_todo_context(payload, root)
        if todo_context is not None:
            contexts.append(todo_context)
        collaboration = _collaboration_context(payload)
        if collaboration is not None:
            contexts.append(collaboration)
        if contexts:
            print(
                _canonical(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "UserPromptSubmit",
                            "additionalContext": "\n\n".join(contexts),
                        }
                    }
                )
            )
        return 0
    # New user input wins; never reuse the pre-compaction interaction cursor.
    # Keep the compact source so the one-shot fallback receives the full bounded
    # packet, while the hook-event guard still prevents cursor replay.
    return _session_start({**payload, "source": "compact"}, root)


def _execution_intent_context(payload: dict[str, Any]) -> str | None:
    """Keep explicit execute-until-done intent visible for the current turn."""
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not _explicit_execution_intent(prompt):
        return None
    if not _advisory_once(payload, "execution-intent"):
        return None
    return (
        "Execution mode is active for the agreed stage. Continue with concrete code or "
        "test actions. Brief progress notes are nonterminal; end at the requested boundary, "
        "a real blocker, or a decision that requires the user."
    )


def _inspect_packet(root: Path) -> dict[str, Any] | None:
    """Read the current packet without binding or mutating State."""
    completed = _command(["inspect"], root)
    if completed.returncode != 0:
        return None
    try:
        document = json.loads(completed.stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(document, dict):
        return None
    candidate = document.get("continuity_state", document)
    if not isinstance(candidate, dict):
        return None
    return _load_resume_packet(_canonical(candidate).encode("utf-8"))


def _stop_continuation(payload: dict[str, Any], root: Path) -> int:
    """Continue one explicit execution turn, with a fail-safe stop boundary.

    Codex's Stop hook creates the next continuation turn when it returns a block
    decision. It must remain silent for questions, stale/read-only State, missing
    packets, and a hook invocation that Codex already continued.
    """
    if payload.get("stop_hook_active") is True:
        return 0
    if _effect_policy() == "observe":
        return 0
    transcript = payload.get("transcript_path")
    cursor = None
    if isinstance(transcript,str) and transcript:
        cursor=derive_recent_interaction_cursor(Path(transcript))
    if cursor is None:
        cursor=_read_cursor(payload)
    if not isinstance(cursor,dict) or cursor.get("response_mode")!="continue-silently":
        return 0
    try:
        from continuity_plane.intent_todo import active_context, load_queue
        from continuity_plane.collaboration_registry import resolve_project,next_task

        registration=resolve_project(root)
        queue_root=Path(registration["control_root"]) if registration else root
        queue = load_queue(queue_root)
        session=payload.get("session_id")
        actor=os.environ.get("CONTINUITY_ASSIGNEE") or session
        active=next((i for i in (queue or {}).get("items",[]) if i.get("status")=="active"),None)
        card=next_task(None,project_id=registration["project_id"],assignee=actor) if registration and actor else None
        owned=bool(session and queue and (queue.get("owner_session_id")==session or
                    (active and card and card.get("assignee")==actor and active.get("task_id")==card["task_id"])))
        if owned and queue.get("status") == "active":
            context = active_context(queue_root)
            if context is not None:
                print(_canonical({"decision": "block", "reason": context}))
                return 0
    except Exception:
        pass
    packet = _inspect_packet(root)
    if packet is None or packet.get("active_work") is None:
        return 0
    next_action = packet.get("next_action")
    if next_action not in {"continue-active-work", "continue", "autorun", "remain-read-only"}:
        return 0
    if packet.get("source_fresh") is not True or packet.get("read_only") is not False:
        return 0
    if packet.get("open_blockers"):
        return 0
    print(_canonical({
        "decision": "block",
        "reason": (
            "Continue the latest authorized user task within the agreed stage. Execute "
            "the next concrete code or test action. Brief progress notes are nonterminal. "
            "End at the requested boundary, a real blocker or a required user decision."
        ),
    }))
    return 0


def _continuity_tool_observation(payload: dict[str, Any], root: Path) -> int:
    tool_name = payload.get("tool_name")
    response = payload.get("tool_response")
    success = not isinstance(response, dict) or response.get("isError") is not True
    _observe_operation_boundary(payload, root, phase="post")
    _observe(
        payload,
        root,
        event_type="posttooluse",
        success=success,
        tool_name=tool_name if isinstance(tool_name, str) else None,
    )
    return 0


def _observe_operation_boundary(
    payload: dict[str, Any], root: Path, *, phase: str
) -> None:
    """Record a local, redacted tool boundary without invoking Continuity."""
    tool_name = payload.get("tool_name")
    if not isinstance(tool_name, str) or not tool_name:
        return
    success = True
    if phase == "post":
        response = payload.get("tool_response")
        if isinstance(response, dict):
            if response.get("isError") is True:
                success = False
            exit_code = response.get("exit_code")
            if type(exit_code) is int:
                success = success and exit_code == 0
    continuity_tool = tool_name.startswith(("mcp__continuity__", "mcp__continuity_search__"))
    effect = _effect_class(_shell_command(payload))
    if success and not continuity_tool and effect is None and not _operation_is_sampled(payload):
        return
    try:
        _observe(
            payload,
            root,
            event_type=f"operation-{phase}",
            success=success,
            tool_name=tool_name,
        )
    except OSError:
        # Telemetry is best effort and must never affect the tool call.
        return


def _load_resume_packet(encoded: bytes) -> dict[str, Any] | None:
    if not encoded or len(encoded) > MAX_PACKET_BYTES:
        return None
    try:
        packet = json.loads(encoded)
    except json.JSONDecodeError:
        return None
    if not isinstance(packet, dict):
        return None
    required = {
        "project_id",
        "revision",
        "active_work",
        "claim",
        "next_action",
        "source_fresh",
        "read_only",
    }
    if not required.issubset(packet):
        return None
    if not isinstance(packet["revision"], int) or packet["revision"] < 0:
        return None
    active = packet["active_work"]
    claim = packet["claim"]
    if (active is None) != (claim is None):
        return None
    if active is not None and (
        not isinstance(active, dict) or not isinstance(claim, dict)
    ):
        return None
    if not isinstance(packet["source_fresh"], bool) or not isinstance(
        packet["read_only"], bool
    ):
        return None
    return packet


def _shell_command(payload: dict[str, Any]) -> str:
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return ""
    command = tool_input.get("command")
    if isinstance(command, str):
        return command
    if isinstance(command, list) and all(isinstance(item, str) for item in command):
        return " ".join(command)
    tool_name = payload.get("tool_name")
    if isinstance(tool_name, str) and re.fullmatch(
        r"(?:tea\s+pulls?\s+(?:create|merge)|gh\s+pr\s+(?:create|merge)|"
        r"glab\s+mr\s+(?:create|merge))",
        tool_name,
        re.IGNORECASE,
    ):
        return tool_name
    return ""


def _recovery_database_path() -> Path | None:
    data = _plugin_data_root()
    if data is None:
        return None
    directory = data
    directory.mkdir(parents=True, exist_ok=True)
    return directory / "recovery-budget.sqlite3"


def _recovery_database() -> sqlite3.Connection | None:
    path = _recovery_database_path()
    if path is None:
        return None
    connection = sqlite3.connect(path, timeout=1.0)
    connection.execute("PRAGMA busy_timeout = 1000")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS recovery_windows (
            session_sha256 TEXT PRIMARY KEY,
            project_root_sha256 TEXT NOT NULL,
            started_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            budget_bytes INTEGER NOT NULL,
            admitted_bytes INTEGER NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS effect_intents_v2 (
            intent_key TEXT PRIMARY KEY,
            resource_key TEXT NOT NULL,
            session_sha256 TEXT NOT NULL,
            tool_use_sha256 TEXT NOT NULL,
            claim_sha256 TEXT NOT NULL,
            effect_class TEXT NOT NULL,
            provider_id TEXT NOT NULL,
            host_id TEXT NOT NULL,
            owner_sha256 TEXT NOT NULL,
            repository_sha256 TEXT NOT NULL,
            worktree_sha256 TEXT NOT NULL,
            branch_sha256 TEXT NOT NULL,
            expires_at REAL NOT NULL
        )
        """
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS effect_intents_v2_resource_idx "
        "ON effect_intents_v2(resource_key)"
    )
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return connection


def _start_recovery_window(
    payload: dict[str, Any], root: Path, *, budget_bytes: int
) -> None:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return
    connection = _recovery_database()
    if connection is None:
        return
    now = time.time()
    with connection:
        connection.execute(
            """
            INSERT OR REPLACE INTO recovery_windows (
                session_sha256, project_root_sha256, started_at, expires_at,
                budget_bytes, admitted_bytes
            ) VALUES (?, ?, ?, ?, ?, 0)
            """,
            (
                _hash(session_id),
                _hash(str(root)),
                now,
                now + RECOVERY_WINDOW_SECONDS,
                budget_bytes,
            ),
        )
    connection.close()


def _active_recovery_budget(
    payload: dict[str, Any], root: Path
) -> tuple[int, int] | None:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    connection = _recovery_database()
    if connection is None:
        return None
    row = connection.execute(
        """
        SELECT budget_bytes, admitted_bytes, expires_at, project_root_sha256
        FROM recovery_windows WHERE session_sha256 = ?
        """,
        (_hash(session_id),),
    ).fetchone()
    connection.close()
    if row is None or row[2] < time.time() or row[3] != _hash(str(root)):
        return None
    return int(row[0]), int(row[1])


def _admit_recovery_output(
    payload: dict[str, Any], root: Path, *, output_bytes: int
) -> tuple[bool, int, int] | None:
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    connection = _recovery_database()
    if connection is None:
        return None
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT budget_bytes, admitted_bytes, expires_at, project_root_sha256
            FROM recovery_windows WHERE session_sha256 = ?
            """,
            (_hash(session_id),),
        ).fetchone()
        if row is None or row[2] < time.time() or row[3] != _hash(str(root)):
            connection.rollback()
            return None
        budget = int(row[0])
        admitted = int(row[1])
        if admitted + output_bytes > budget:
            connection.rollback()
            return False, budget, admitted
        admitted += output_bytes
        connection.execute(
            "UPDATE recovery_windows SET admitted_bytes = ? WHERE session_sha256 = ?",
            (admitted, _hash(session_id)),
        )
        connection.commit()
        return True, budget, admitted
    finally:
        connection.close()


def _is_recovery_read(command: str) -> bool:
    return bool(_RECOVERY_SOURCE_RE.search(command))


def _is_unbounded_recovery_read(command: str) -> bool:
    if not _is_recovery_read(command):
        return False
    for segment in re.split(r"(?:&&|\|\||[;|])", command):
        try:
            words = shlex.split(segment)
        except ValueError:
            continue
        while words and ("=" in words[0] or words[0] in {"command", "env", "sudo"}):
            words.pop(0)
        if words and Path(words[0]).name in _WHOLE_FILE_READERS:
            return True
    return False


def _tool_response_bytes(payload: dict[str, Any]) -> int:
    response = payload.get("tool_response")
    if isinstance(response, str):
        return len(response.encode("utf-8"))
    return len(_canonical(response).encode("utf-8"))


def _repository_sha256(root: Path) -> str:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        completed = None
    if completed is not None and completed.returncode == 0:
        value = Path(completed.stdout.strip())
        if not value.is_absolute():
            value = root / value
        try:
            return _hash(str(value.resolve()))
        except OSError:
            pass
    return _hash(str(root.resolve()))


def _delivery_workspace_registry(
    root: Path,
    project_id: str,
) -> dict[str, Any] | None:
    path = root / ".continuity/local/delivery-workspaces.json"
    profile = root / ".continuity/project.yaml"
    try:
        if path.is_symlink():
            return None
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    fields = {
        "schema_version",
        "project_id",
        "project_profile_sha256",
        "workspaces",
        "registry_sha256",
    }
    if (
        not isinstance(document, dict)
        or set(document) != fields
        or document.get("schema_version") != DELIVERY_WORKSPACE_REGISTRY_SCHEMA
        or document.get("project_id") != project_id
        or document.get("project_profile_sha256") != _file_hash(profile)
        or document.get("registry_sha256")
        != _hash(
            _canonical(
                {
                    key: value
                    for key, value in document.items()
                    if key != "registry_sha256"
                }
            )
        )
        or not isinstance(document.get("workspaces"), list)
    ):
        return None
    seen: set[str] = set()
    for item in document["workspaces"]:
        if (
            not isinstance(item, dict)
            or set(item)
            != {
                "workspace_id",
                "workspace_root",
                "repository_sha256",
                "allowed_effects",
            }
            or not isinstance(item.get("workspace_id"), str)
            or not item["workspace_id"]
            or item["workspace_id"] in seen
            or not isinstance(item.get("workspace_root"), str)
            or not Path(item["workspace_root"]).is_absolute()
            or not isinstance(item.get("repository_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", item["repository_sha256"])
            or not isinstance(item.get("allowed_effects"), list)
            or not item["allowed_effects"]
            or item["allowed_effects"] != sorted(set(item["allowed_effects"]))
        ):
            return None
        seen.add(item["workspace_id"])
    return document


def _registered_governance_root(
    workdir: Path,
    *,
    effect_action: str,
    search_roots: list[Path] | None = None,
) -> Path | None:
    """Resolve an effect worktree to its registered governance root.

    This is a bounded fallback for hosts that do not deliver a persistent Session
    binding to hooks. It only accepts an exact, integrity-checked workspace entry
    and rejects ambiguous matches.
    """
    try:
        target = workdir.resolve()
    except OSError:
        return None
    roots = search_roots
    if roots is None:
        configured = os.environ.get("CONTINUITY_PROJECT_ROOTS", "")
        roots = [Path(item) for item in configured.split(os.pathsep) if item]
        projects = Path.home() / "Projects"
        try:
            roots.extend(
                item
                for item in projects.iterdir()
                if item.is_dir()
            )
        except OSError:
            pass
    matches: list[Path] = []
    for candidate in roots[:256]:
        registry_path = candidate / ".continuity/local/delivery-workspaces.json"
        profile = candidate / ".continuity/project.yaml"
        if not registry_path.is_file() or not profile.is_file():
            continue
        try:
            document = json.loads(registry_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        project_id = document.get("project_id") if isinstance(document, dict) else None
        if not isinstance(project_id, str):
            continue
        try:
            verified = _delivery_workspace_registry(candidate, project_id)
        except OSError:
            continue
        if verified is None:
            continue
        repository_sha256 = _repository_sha256(target)
        for item in verified["workspaces"]:
            workspace = Path(item["workspace_root"]).resolve()
            try:
                target.relative_to(workspace)
            except (TypeError, ValueError):
                continue
            if (
                item["repository_sha256"] == repository_sha256
                and effect_action in item["allowed_effects"]
            ):
                matches.append(candidate.resolve())
                break
    unique = sorted(set(matches))
    return unique[0] if len(unique) == 1 else None


def _tool_workdir(payload: dict[str, Any], root: Path) -> Path | None:
    tool_input = payload.get("tool_input")
    value = tool_input.get("workdir") if isinstance(tool_input, dict) else None
    if value is None:
        value = payload.get("cwd")
    if not isinstance(value, str) or not value:
        return root
    path = Path(value)
    if not path.is_absolute():
        path = root / path
    try:
        return path.resolve()
    except OSError:
        return None


def _git_toplevel(root: Path) -> Path | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or not completed.stdout.strip():
        return None
    try:
        return Path(completed.stdout.strip()).resolve()
    except OSError:
        return None


def _source_control_effect_root(
    payload: dict[str, Any],
    root: Path,
    claim: dict[str, Any],
    *,
    project_id: str,
    effect_action: str,
) -> Path | None:
    scopes = claim.get("scope_owners")
    repo_scopes = {
        item.get("scope_ref")
        for item in scopes or []
        if isinstance(item, dict) and item.get("scope_kind") == "repo"
    }
    tool_input = payload.get("tool_input")
    explicit_workdir = (
        isinstance(tool_input, dict)
        and isinstance(tool_input.get("workdir"), str)
        and bool(tool_input.get("workdir"))
    )
    if not explicit_workdir and repo_scopes:
        registry = _delivery_workspace_registry(root, project_id)
        if registry is None:
            return None
        candidates: list[Path] = []
        for item in registry["workspaces"]:
            if (
                f"repo://{item['workspace_id']}" not in repo_scopes
                or effect_action not in item["allowed_effects"]
            ):
                continue
            workspace = Path(item["workspace_root"]).resolve()
            if (
                workspace.is_dir()
                and _repository_sha256(workspace) == item["repository_sha256"]
            ):
                candidates.append(workspace)
        return candidates[0] if len(candidates) == 1 else None
    workdir = _tool_workdir(payload, root)
    governance_repository = _git_toplevel(root)
    effect_repository = _git_toplevel(workdir) if workdir is not None else None
    if governance_repository is None or effect_repository is None:
        return None
    if _repository_sha256(effect_repository) == _repository_sha256(
        governance_repository
    ):
        return effect_repository if not repo_scopes else None
    registry = _delivery_workspace_registry(root, project_id)
    if registry is None:
        return None
    repository_sha256 = _repository_sha256(effect_repository)
    for item in registry["workspaces"]:
        workspace = Path(item["workspace_root"]).resolve()
        try:
            workdir.relative_to(workspace)
        except (TypeError, ValueError):
            continue
        if (
            item["repository_sha256"] == repository_sha256
            and f"repo://{item['workspace_id']}" in repo_scopes
            and effect_action in item["allowed_effects"]
        ):
            return workspace
    return None


def _git_branch(root: Path) -> str:
    try:
        symbolic = subprocess.run(
            ["git", "-C", str(root), "symbolic-ref", "--short", "-q", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if symbolic.returncode == 0 and symbolic.stdout.strip():
            return symbolic.stdout.strip()
        detached = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if detached.returncode == 0 and detached.stdout.strip():
            return f"detached:{detached.stdout.strip()}"
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def _effect_resource_identity(payload: dict[str, Any], root: Path) -> dict[str, str] | None:
    session_id = payload.get("session_id")
    tool_use_id = payload.get("tool_use_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    if not isinstance(tool_use_id, str) or not tool_use_id:
        tool_use_id = _hash(_shell_command(payload))
    provider = payload.get("provider") or os.environ.get("CONTINUITY_PROVIDER") or "codex"
    host = payload.get("host_id") or os.environ.get("CONTINUITY_HOST_ID") or socket.gethostname()
    repository = _repository_sha256(root)
    worktree = _hash(str(root.resolve()))
    branch = _hash(_git_branch(root))
    resource_key = _hash(
        _canonical(
            {
                "provider": str(provider),
                "host": str(host),
                "repository": repository,
                "worktree": worktree,
                "branch": branch,
            }
        )
    )
    return {
        "session_sha256": _hash(session_id),
        "tool_use_sha256": _hash(tool_use_id),
        "resource_key": resource_key,
        "provider_id": _hash(str(provider)),
        "host_id": _hash(str(host)),
        "repository_sha256": repository,
        "worktree_sha256": worktree,
        "branch_sha256": branch,
    }


def _effect_identity(
    payload: dict[str, Any], root: Path, claim: dict[str, Any]
) -> dict[str, str] | None:
    identity = _effect_resource_identity(payload, root)
    owner = claim.get("actor_ref")
    if identity is None or not isinstance(owner, str) or not owner:
        return None
    intent_key = _hash(
        _canonical(
            {
                "provider": identity["provider_id"],
                "host": identity["host_id"],
                "owner": _hash(owner),
                "repository": identity["repository_sha256"],
                "worktree": identity["worktree_sha256"],
                "branch": identity["branch_sha256"],
            }
        )
    )
    return {**identity, "intent_key": intent_key, "owner_sha256": _hash(owner)}


def _acquire_effect_intent(
    payload: dict[str, Any],
    root: Path,
    *,
    effect_class: str,
    claim: dict[str, Any],
) -> bool:
    identity = _effect_identity(payload, root, claim)
    claim_id = claim.get("claim_id")
    if identity is None or not isinstance(claim_id, str) or not claim_id:
        return False
    connection = _recovery_database()
    if connection is None:
        return False
    now = time.time()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT session_sha256, expires_at
            FROM effect_intents_v2 WHERE resource_key = ?
            """,
            (identity["resource_key"],),
        ).fetchone()
        if (
            row is not None
            and row[1] >= now
            and row[0] != identity["session_sha256"]
        ):
            connection.rollback()
            return False
        connection.execute(
            """
            INSERT OR REPLACE INTO effect_intents_v2 (
                intent_key, resource_key, session_sha256, tool_use_sha256,
                claim_sha256, effect_class, provider_id, host_id, owner_sha256,
                repository_sha256, worktree_sha256, branch_sha256, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                identity["intent_key"],
                identity["resource_key"],
                identity["session_sha256"],
                identity["tool_use_sha256"],
                _hash(claim_id),
                effect_class,
                identity["provider_id"],
                identity["host_id"],
                identity["owner_sha256"],
                identity["repository_sha256"],
                identity["worktree_sha256"],
                identity["branch_sha256"],
                now + EFFECT_INTENT_SECONDS,
            ),
        )
        connection.commit()
        return True
    finally:
        connection.close()


def _release_effect_intent(payload: dict[str, Any]) -> None:
    session_id = payload.get("session_id")
    tool_use_id = payload.get("tool_use_id")
    if not isinstance(session_id, str) or not session_id:
        return
    if not isinstance(tool_use_id, str) or not tool_use_id:
        tool_use_id = _hash(_shell_command(payload))
    connection = _recovery_database()
    if connection is None:
        return
    with connection:
        connection.execute(
            """
            DELETE FROM effect_intents_v2
            WHERE session_sha256 = ? AND tool_use_sha256 = ?
            """,
            (
                _hash(session_id),
                _hash(tool_use_id),
            ),
        )
    connection.close()


def _effect_class(command: str) -> str | None:
    for effect_class, pattern in _EFFECT_PATTERNS:
        if pattern.search(command):
            return effect_class
        if effect_class == "remote-effect" and _rsync_has_remote_endpoint(command):
            return effect_class
    return None


def _rsync_has_remote_endpoint(command: str) -> bool:
    try:
        tokens = shlex.split(command)
    except ValueError:
        return bool(re.search(r"(?:^|[;&|]\s*)rsync\b", command, re.IGNORECASE))
    in_rsync = False
    for token in tokens:
        if token in {";", "&&", "||", "|"}:
            in_rsync = False
            continue
        if Path(token).name.lower() == "rsync":
            in_rsync = True
            continue
        if not in_rsync or token.startswith("-"):
            continue
        if token.lower().startswith("rsync://"):
            return True
        if re.match(r"^[A-Za-z]:[\\/]", token):
            continue
        if ":" not in token:
            continue
        authority = token.split(":", 1)[0]
        if authority and "/" not in authority and "\\" not in authority:
            return True
    return False


def _effect_action(command: str, effect_class: str) -> str:
    lowered = command.lower()
    if effect_class == "source-control":
        if re.search(r"\bgit\s+(?:rebase|reset)\b", lowered) or re.search(
            r"\bgit\s+commit\b[^;&|]*\s--amend\b",
            lowered,
        ):
            return "source-control.history-rewrite"
        if re.search(r"\bgit\s+push\b", lowered):
            return "source-control.push"
        if re.search(
            r"\b(?:tea\s+pulls?\s+create|gh\s+pr\s+create|glab\s+mr\s+create)\b",
            lowered,
        ):
            return "source-control.pr"
        if re.search(
            r"\b(?:git\s+merge|tea\s+pulls?\s+merge|gh\s+pr\s+merge|glab\s+mr\s+merge)\b",
            lowered,
        ):
            return "source-control.merge"
        if re.search(r"\b(?:git\s+tag|tea\s+releases?|gh\s+release|glab\s+release)\b", lowered):
            return "source-control.release"
        return "source-control.local"
    if effect_class == "deployment":
        return "deployment.deploy"
    if effect_class == "remote-effect":
        return "remote-effect.install-verification"
    if effect_class == "package-publish":
        return "package-publish.publish"
    return effect_class


def _scope_allows(
    effect_class: str, effect_action: str, claim: dict[str, Any]
) -> bool:
    scopes = claim.get("scope_owners")
    if not isinstance(scopes, list) or not scopes:
        return False
    effect_scopes = {
        scope.get("scope_ref")
        for scope in scopes
        if isinstance(scope, dict) and scope.get("scope_kind") == "effect"
    }
    if effect_scopes:
        if effect_action in effect_scopes:
            return True
        return effect_action == "source-control.local" and any(
            isinstance(scope_ref, str) and scope_ref.startswith("source-control.")
            for scope_ref in effect_scopes
        )
    if effect_action == "source-control.local":
        return all(
            isinstance(scope, dict)
            and isinstance(scope.get("scope_kind"), str)
            and isinstance(scope.get("scope_ref"), str)
            and bool(scope["scope_ref"])
            for scope in scopes
        )
    return False


def _deny_tool(reason: str) -> None:
    print(
        _canonical(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        )
    )


def _pretooluse(payload: dict[str, Any], root: Path) -> int:
    tool_name = payload.get("tool_name")
    command = _shell_command(payload)
    _observe_operation_boundary(payload, root, phase="pre")
    if tool_name != "Bash" and _effect_class(command) is None:
        return 0
    recovery_budget = _active_recovery_budget(payload, root)
    if recovery_budget is not None and _is_unbounded_recovery_read(command):
        budget, admitted = recovery_budget
        strict = _effect_policy() == "strict"
        _observe(
            payload,
            root,
            event_type="recovery-read",
            success=not strict,
            tool_name="Bash",
            decision="deny" if strict else "observe",
            recovery_read_bytes=admitted,
            recovery_read_budget_bytes=budget,
            tool_output_bytes=0,
            context_admitted=not strict,
        )
        if strict:
            _deny_tool(
                "Continuity blocked an unbounded recovery read; use the current "
                "bounded projection or an explicit line/range limit."
            )
        return 0
    effect_class = _effect_class(command)
    if effect_class is None:
        return 0
    effect_action = _effect_action(command, effect_class)
    if _effect_policy() != "strict":
        _observe(
            payload,
            root,
            event_type="pretooluse",
            success=True,
            tool_name="Bash",
            effect_class=effect_class,
            decision="observe",
        )
        return 0
    completed = _command(["resume"], root)
    packet = (
        _load_resume_packet(completed.stdout.strip().encode("utf-8"))
        if completed.returncode == 0
        else None
    )
    active = packet.get("active_work") if packet is not None else None
    claim = packet.get("claim") if packet is not None else None
    writable = (
        packet is not None
        and packet.get("read_only") is False
        and packet.get("source_fresh") is True
        and packet.get("checkpoint_verified") is True
        and packet.get("lease_valid") is True
        and isinstance(active, dict)
        and isinstance(claim, dict)
        and claim.get("status", "active") == "active"
    )
    if not writable:
        reason = (
            f"Continuity blocked {effect_class}: an active Work, active claim, "
            "fresh source, valid lease, and verified checkpoint are required."
        )
        _observe(
            payload,
            root,
            event_type="pretooluse",
            success=False,
            tool_name="Bash",
            effect_class=effect_class,
            decision="deny",
        )
        _deny_tool(reason)
        return 0
    assert isinstance(claim, dict)
    if not _scope_allows(effect_class, effect_action, claim):
        reason = (
            f"Continuity blocked {effect_class}: the active claim scope does not "
            f"authorize {effect_action}."
        )
        _observe(
            payload,
            root,
            event_type="pretooluse",
            success=False,
            tool_name="Bash",
            effect_class=effect_class,
            decision="deny",
        )
        _deny_tool(reason)
        return 0
    effect_root = root
    if effect_class == "source-control":
        project_id = packet.get("project_id") if packet is not None else None
        effect_root = (
            _source_control_effect_root(
                payload,
                root,
                claim,
                project_id=project_id,
                effect_action=effect_action,
            )
            if isinstance(project_id, str) and project_id
            else None
        )
        if effect_root is None:
            reason = (
                "Continuity blocked source-control: the command workdir is not "
                "the governance repository or a registered and claimed delivery "
                "workspace."
            )
            _observe(
                payload,
                root,
                event_type="pretooluse",
                success=False,
                tool_name="Bash",
                effect_class=effect_class,
                decision="deny-workspace",
            )
            _deny_tool(reason)
            return 0
    if not _acquire_effect_intent(
        payload, effect_root, effect_class=effect_class, claim=claim
    ):
        reason = (
            f"Continuity blocked {effect_class}: another active session holds the "
            "repository effect intent; wait for its result or coordinate the action."
        )
        _observe(
            payload,
            root,
            event_type="pretooluse",
            success=False,
            tool_name="Bash",
            effect_class=effect_class,
            decision="deny-conflict",
        )
        _deny_tool(reason)
        return 0
    _observe(
        payload,
        root,
        event_type="pretooluse",
        success=True,
        tool_name="Bash",
        effect_class=effect_class,
        decision="allow",
    )
    return 0


def _posttooluse(payload: dict[str, Any], root: Path) -> int:
    command = _shell_command(payload)
    _observe_operation_boundary(payload, root, phase="post")
    if payload.get("tool_name") != "Bash" and _effect_class(command) is None:
        return 0
    if _effect_policy() == "observe":
        return 0
    if _effect_class(command) is not None:
        _release_effect_intent(payload)
    if not _is_recovery_read(command):
        return 0
    output_bytes = _tool_response_bytes(payload)
    result = _admit_recovery_output(payload, root, output_bytes=output_bytes)
    if result is None:
        return 0
    admitted, budget, cumulative = result
    _observe(
        payload,
        root,
        event_type="recovery-read",
        success=admitted,
        tool_name="Bash",
        decision="allow" if admitted else "deny",
        recovery_read_bytes=cumulative,
        recovery_read_budget_bytes=budget,
        tool_output_bytes=output_bytes,
        context_admitted=admitted,
    )
    if not admitted:
        if _effect_policy() == "strict":
            _stop(
                "Continuity recovery read budget exceeded; use the current bounded "
                "projection or a smaller explicit range."
            )
    return 0


def _precompact(payload: dict[str, Any], root: Path) -> int:
    try:
        from continuity_plane.lifecycle import handle_event
        handle_event({**payload, "cwd": str(root), "hook_event_name": "PreCompact"}, host="codex")
    except (OSError, ValueError, TypeError, KeyError, ImportError):
        pass
    if _effect_policy() == "observe" or os.environ.get("CONTINUITY_STATE_CHECKPOINTS") != "1":
        return 0
    _write_cursor(payload)
    _skill_lock_path()
    completed = _command(["checkpoint", "create"], root)
    success = completed.returncode == 0
    _observe(payload, root, event_type="precompact", success=success)
    if not success and _effect_policy() == "strict":
        _stop("Continuity checkpoint creation failed; compaction was stopped.")
    return 0


def _restore_shared_handoff(payload: dict[str, Any], root: Path) -> bool:
    if os.environ.get("CONTINUITY_STATE_CHECKPOINTS") == "1":
        return False
    try:
        from continuity_plane.lifecycle import handle_event
        result=handle_event({**payload,"cwd":str(root)},host="codex")
        if "hookSpecificOutput" in result or result.get("status")=="already-delivered":
            try:
                _clear_continuation_pending(payload,root)
            except OSError:
                pass
            if "hookSpecificOutput" in result:
                print(_canonical(result))
            return True
    except (OSError,ValueError,TypeError,KeyError,ImportError):
        pass
    return False


def _postcompact(payload: dict[str, Any], root: Path) -> int:
    if _effect_policy() == "observe" or os.environ.get("CONTINUITY_STATE_CHECKPOINTS") != "1":
        _restore_shared_handoff(payload,root)
        return 0
    # Adoption guidance is useful even if State verification subsequently fails.
    _write_continuation_pending(payload, root)
    completed = _command(["checkpoint", "verify"], root)
    success = completed.returncode == 0
    _observe(
        payload,
        root,
        event_type="postcompact",
        success=success,
        canary_passed=success,
    )
    if not success and _effect_policy() == "strict":
        _stop("Continuity checkpoint verification failed; continuation was stopped.")
    _restore_shared_handoff(payload,root)
    return 0


def _session_start(payload: dict[str, Any], root: Path) -> int:
    if os.environ.get("CONTINUITY_STATE_CHECKPOINTS") != "1":
        if _restore_shared_handoff(payload, root):
            return 0
        return _session_start_fallback(payload, root, failed_gate="session-handoff-unbound")
    if payload.get("source") == "compact":
        if _restore_shared_handoff(payload,root):
            return 0
    cursor_path = (
        None
        if payload.get("hook_event_name") == "UserPromptSubmit"
        else _cursor_path(payload)
    )
    skill_lock_path = _skill_lock_path()
    arguments = ["resume"]
    if cursor_path is not None and cursor_path.is_file():
        arguments.extend(["--interaction-cursor", str(cursor_path)])
    if skill_lock_path is not None:
        arguments.extend(["--skill-lock", str(skill_lock_path)])
    completed = _command(arguments, root)
    success = completed.returncode == 0
    if not success:
        if _effect_policy() == "auto":
            return _session_start_fallback(payload, root, failed_gate="resume_unavailable")
        _observe(payload, root, event_type="session-start", success=False)
        if _effect_policy() == "strict":
            _state_sync_notice(
                "Continuity State sync is temporarily unavailable. Continue ordinary "
                "project work; retry State at the next lifecycle boundary."
            )
        return 0
    encoded = completed.stdout.strip().encode("utf-8")
    packet = _load_resume_packet(encoded)
    if packet is None:
        if _effect_policy() == "auto":
            return _session_start_fallback(payload, root, failed_gate="resume_packet")
        _observe(payload, root, event_type="session-start", success=False)
        if _effect_policy() == "strict":
            _state_sync_notice(
                "Continuity State returned no usable recovery packet. Continue ordinary "
                "project work; no stale state was injected."
            )
        return 0
    if packet.get("active_work") is not None and packet.get("source_fresh") is True and packet.get("read_only") is False and (
        packet.get("checkpoint_verified") is not True or packet.get("lease_valid") is not True
    ):
        if _effect_policy() == "auto":
            return _session_start_fallback(payload, root, failed_gate="recovery_health")
        return 0
    projection_path = root / ".continuity/status-projection.json"
    projection_stale = (
        projection_path.exists()
        and not _status_projection_is_current(root, packet)
    )
    if (
        packet.get("source_fresh") is True
        and packet.get("read_only") is True
    ) or projection_stale:
        if _effect_policy() == "auto":
            return _session_start_fallback(
                payload, root, failed_gate="projection_fresh" if projection_stale else "state_read_only"
            )
        hint = _startup_search_context(root)
        _observe(
            payload,
            root,
            event_type="session-start",
            success=False,
            source_refreshed=False,
        )
        if _effect_policy() == "strict":
            _state_sync_notice(
                "Continuity State lease or projection requires synchronization. "
                "Continue ordinary project work; no old Work was injected."
            )
        elif hint is not None:
            print(
                _canonical(
                    {
                        "continue": True,
                        "hookSpecificOutput": {
                            "hookEventName": "SessionStart",
                            "additionalContext": hint,
                        },
                    }
                )
            )
        return 0
    if _effect_policy() != "strict" and (
        packet.get("source_fresh") is False
        or packet.get("read_only") is True
    ):
        if _effect_policy() == "auto":
            return _session_start_fallback(payload, root, failed_gate="source_fresh")
        hint = _startup_search_context(root)
        _observe(
            payload,
            root,
            event_type="session-start",
            success=False,
            source_refreshed=False,
        )
        if hint is not None:
            print(
                _canonical(
                    {
                        "continue": True,
                        "hookSpecificOutput": {
                            "hookEventName": "SessionStart",
                            "additionalContext": hint,
                        },
                    }
                )
            )
        return 0
    if packet.get("source_fresh") is True and packet.get("read_only") is False:
        binding_payload = {
            **payload,
            "tool_name": "continuity_resume",
            "tool_input": {"root": str(root)},
            "tool_response": {"structuredContent": packet, "isError": False},
        }
        binding_result = _record_resume_binding(binding_payload)
        if binding_result == "conflict":
            if _effect_policy() == "auto":
                return _session_start_fallback(payload, root, failed_gate="project_binding")
            if _effect_policy() == "strict":
                _state_sync_notice(
                    "Continuity State binding conflicts with the current root. Continue "
                    "ordinary project work; no recovery packet was injected."
                )
            return 0
        if packet.get("active_work") is None or packet.get("claim") is None:
            if _effect_policy() == "auto":
                return _session_start_fallback(payload, root, failed_gate=None)
            hint = _startup_search_context(root)
            if hint is not None:
                print(
                    _canonical(
                        {
                            "continue": True,
                            "hookSpecificOutput": {
                                "hookEventName": "SessionStart",
                                "additionalContext": hint,
                            },
                        }
                    )
                )
            return 0
        if _effect_policy() == "observe":
            return 0
    source_refreshed = False
    if packet.get("source_fresh") is False:
        refreshed = _command(["attach", "refresh"], root)
        if refreshed.returncode != 0:
            _observe(
                payload,
                root,
                event_type="session-start",
                success=False,
                source_refreshed=False,
            )
            _state_sync_notice(
                "Continuity State source refresh failed. Continue ordinary project "
                "work; retry State synchronization later."
            )
            return 0
        source_refreshed = True
        _observe(
            payload,
            root,
            event_type="session-start",
            success=False,
            source_refreshed=True,
        )
        _state_sync_notice(
            "Continuity State source proposal was refreshed and awaits checkpoint "
            "approval. Continue ordinary project work."
        )
        return 0
    if payload.get("source") == "compact":
        requested_budget = packet.get("recovery_read_budget_bytes")
        budget = (
            requested_budget
            if isinstance(requested_budget, int)
            and 0 < requested_budget <= RECOVERY_READ_BUDGET_BYTES
            else RECOVERY_READ_BUDGET_BYTES
        )
        _start_recovery_window(payload, root, budget_bytes=budget)
    context = _continuation_context(packet, source=str(payload.get("source", "startup")))
    collaboration = _collaboration_context(payload)
    if collaboration is not None:
        context = context + "\n\n" + collaboration if context else collaboration
    if context is None:
        if _effect_policy() == "auto":
            return _session_start_fallback(payload, root, failed_gate="context_budget")
        _state_sync_notice(
            "Continuity recovery context exceeded its byte budget. Continue ordinary "
            "project work; no oversized context was injected."
        )
        return 0
    response = {
        "continue": True,
        "hookSpecificOutput": {
            "hookEventName": payload.get("hook_event_name", "SessionStart"),
            "additionalContext": context,
        },
    }
    if payload.get("source") == "startup":
        project_id = packet.get("project_id")
        if not isinstance(project_id, str) or not project_id:
            project_id = "project"
        response["systemMessage"] = (
            f"Continuity active · {project_id} · revision {packet['revision']}"
        )
    print(_canonical(response))
    try:
        _meter_context(payload, root, context)
        _clear_continuation_pending(payload, root)
        _observe(
            payload,
            root,
            event_type=(
                "prompt-recovery"
                if payload.get("hook_event_name") == "UserPromptSubmit"
                else "session-start"
            ),
            success=True,
            source_refreshed=source_refreshed,
            context_emitted=True,
        )
    except OSError:
        pass
    return 0


def main() -> int:
    if os.environ.get('CONTINUITY_DISABLED')=='1':
        return 0
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, TypeError):
        return 0
    if not isinstance(payload, dict) or not isinstance(payload.get("cwd"), str):
        return 0
    event = payload.get("hook_event_name")
    continuity_tool_name = str(payload.get("tool_name", ""))
    if event == "PostToolUse" and (
        continuity_tool_name.startswith("mcp__continuity__")
        or continuity_tool_name.startswith("mcp__continuity_search__")
        or continuity_tool_name in CONTINUITY_RESUME_TOOLS
    ):
        try:
            if payload.get("tool_name") in CONTINUITY_RESUME_TOOLS:
                _record_resume_binding(payload)
            tool_input = payload.get("tool_input")
            requested_root = tool_input.get("root") if isinstance(tool_input, dict) else None
            observation_root = (
                Path(requested_root)
                if isinstance(requested_root, str) and Path(requested_root).is_absolute()
                else Path(payload["cwd"])
            )
            return _continuity_tool_observation(payload, observation_root)
        except (OSError, ValueError):
            return 0
    if event == "UserPromptSubmit":
        if _effect_policy() != "auto":
            return 0
        try:
            data = _plugin_data_root()
            session_id = payload.get("session_id")
            if data is None or not isinstance(session_id, str) or not session_id:
                return 0
            (data / "continuation-pending").mkdir(parents=True, exist_ok=True)
            pattern = f"{_hash(session_id)}-*.json"
            if next((data / "continuation-pending").glob(pattern), None) is None:
                # The short line first: a host that cuts long context keeps it.
                context = "\n".join(filter(None, [_pointer_line(payload), _collaboration_context(payload)]))
                if context:
                    print(
                        _canonical(
                            {
                                "hookSpecificOutput": {
                                    "hookEventName": "UserPromptSubmit",
                                    "additionalContext": context,
                                }
                            }
                        )
                    )
                return 0
        except OSError:
            return 0
    if event in {"PreToolUse", "PostToolUse"}:
        command = _shell_command(payload)
        if _effect_class(command) is None and not _is_recovery_read(command):
            try:
                root = _local_project_root(payload["cwd"])
                if root is not None:
                    _observe_operation_boundary(
                        payload,
                        root,
                        phase="pre" if event == "PreToolUse" else "post",
                    )
            except (OSError, RuntimeError, ValueError):
                pass
            return 0
    binding_path = _session_binding_path(payload)
    bound_root = _session_bound_root(payload)
    if binding_path is not None and binding_path.exists() and bound_root is None:
        if _effect_policy() != "strict":
            return 0
        if event == "PreToolUse":
            _deny_tool(
                "Continuity session project binding is invalid; external effects "
                "remain blocked."
            )
        elif event == "SessionStart":
            _state_sync_notice(
                "Continuity State binding is invalid. Continue ordinary project work; "
                "no recovery packet was injected."
            )
        else:
            _stop(
                "Continuity session project binding is invalid; lifecycle State work "
                "was stopped."
            )
        return 0
    discovered_root = None
    if event in {"PreToolUse", "PostToolUse"}:
        command = _shell_command(payload)
        effect_class = _effect_class(command)
        tool_input = payload.get("tool_input")
        explicit_workdir = (
            isinstance(tool_input, dict)
            and isinstance(tool_input.get("workdir"), str)
            and bool(tool_input.get("workdir"))
        )
        if effect_class is not None and explicit_workdir:
            effect_action = _effect_action(command, effect_class)
            workdir = _tool_workdir(payload, Path(payload["cwd"]).resolve())
            if workdir is not None:
                discovered_root = _registered_governance_root(
                    workdir,
                    effect_action=effect_action,
                )
    # An exact registered delivery workspace is stronger than a stale session
    # root for effect accounting. This lets an already-running Session recover
    # from a host-side binding that still points at another project without
    # granting arbitrary cross-project access.
    try:
        root = discovered_root or bound_root or _project_root(payload["cwd"])
    except (OSError, RuntimeError, ValueError):
        # Ambiguous or unavailable discovery must never stop ordinary work.
        return 0
    if root is None:
        return 0
    try:
        if event == "PreCompact":
            return _precompact(payload, root)
        if event == "PostCompact":
            return _postcompact(payload, root)
        if event == "SessionStart":
            return _session_start(payload, root)
        if event == "UserPromptSubmit":
            return _prompt_recovery(payload, root)
        if event == "Stop":
            return _stop_continuation(payload, root)
        if event == "PreToolUse":
            return _pretooluse(payload, root)
        if event == "PostToolUse":
            return _posttooluse(payload, root)
    except (OSError, RuntimeError, subprocess.SubprocessError):
        if event == "UserPromptSubmit":
            return _session_start_fallback(payload, root, failed_gate="hook_execution")
        if event == "SessionStart" and _effect_policy() == "auto":
            return _session_start_fallback(payload, root, failed_gate="hook_execution")
        _observe(payload, root, event_type="hook-error", success=False)
        if _effect_policy() != "strict":
            return 0
        if event == "PreToolUse":
            _deny_tool(
                "Continuity authority is unavailable; external effects remain blocked."
            )
            return 0
        if event == "SessionStart":
            _state_sync_notice(
                "Continuity State lifecycle sync failed. Continue ordinary project work; "
                "retry State at the next lifecycle boundary."
            )
        else:
            _stop("Continuity lifecycle hook failed; this lifecycle operation was stopped.")
    return 0


def advisory_main() -> int:
    """Observe ordinary local tool boundaries without any State or effect policy."""
    if os.environ.get('CONTINUITY_DISABLED')=='1': return 0
    try:
        encoded = sys.stdin.read(512 * 1024 + 1)
        if len(encoded) > 512 * 1024:
            return 0
        payload = json.loads(encoded)
    except (OSError, ValueError, TypeError, RecursionError):
        return 0
    if not isinstance(payload, dict) or not isinstance(payload.get("cwd"), str):
        return 0
    event = payload.get("hook_event_name")
    if event not in {"PreToolUse", "PostToolUse"}:
        return 0
    try:
        tool_input = payload.get("tool_input")
        explicit_root = tool_input.get("root") if isinstance(tool_input, dict) else None
        tool_name = str(payload.get("tool_name", ""))
        bound = _session_bound_root(payload)
        root = bound or _local_project_root(payload["cwd"])
        workdir = tool_input.get("workdir") if isinstance(tool_input, dict) else None
        if isinstance(workdir, str) and Path(workdir).is_absolute():
            root = _local_project_root(workdir)
        if tool_name.startswith(("mcp__continuity__", "mcp__continuity_search__")) and isinstance(explicit_root, str) and Path(explicit_root).is_absolute():
            root = _local_project_root(explicit_root)
        if root is not None:
            if event == "PreToolUse" and _take_continuation_pending(payload, root) is not None:
                # A missed lifecycle entry must not make the next tool a State gate.
                context = (
                    "Continue ordinary project work from the native continuation and latest user intent. "
                    "Do not repeat answered input or narrate recovery. " + _adoption_context()
                )
                print(_canonical({"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "additionalContext": context,
                }}))
                _meter_context(payload, root, context)
            _observe_operation_boundary(
                payload, root, phase="pre" if event == "PreToolUse" else "post"
            )
            contexts: list[str] = []
            if event == "PreToolUse":
                bounded = _bounded_code_read_context(payload)
                if bounded is not None:
                    contexts.append(bounded)
            if event == "PostToolUse":
                from continuity_plane.controller_awareness import notice
                changed=notice(payload,root=root,max_bytes=512)
                if changed: contexts.append(changed)
                live = _live_command_poll_context(payload)
                if live is not None:
                    contexts.append(live)
                progress = _progress_context(payload)
                if progress is not None:
                    contexts.append(progress)
            if contexts:
                print(_canonical({
                    "hookSpecificOutput": {
                        "hookEventName": event,
                        "additionalContext": " ".join(contexts),
                    }
                }))
                _meter_context(payload, root, " ".join(contexts))
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
