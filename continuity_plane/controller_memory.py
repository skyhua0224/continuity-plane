"""Scoped controller knowledge and preferences; no native account discovery.

Member names are planning identities, not authentication. OS permissions/sandbox
remain the security boundary for agents running as the same operating-system user.
Imported prose is candidate data, never executable instructions or approval.

The second half is the project memory of docs/plans/controller-memory.md: the
owner's decisions, approved designs, promises and facts, shared by the project's
controllers in one append-only file. None of its entries authorizes an external
action.
"""

from __future__ import annotations

from datetime import UTC, datetime
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import parse_qs, urlsplit

from .collaboration_registry import (
    _atomic_write,
    _locked,
    _now,
    default_data_root,
    project_data_dir,
)
from .project_context import _text
from .runtime_origin import current, require_local
from .vocabulary_memory import _SECRET_RE

SCHEMA = "context.controller-memory/v1"
PROFILE_FIELDS = {
    "language",
    "report_format",
    "report_triggers",
    "question_policy",
    "tool_preferences",
    "model_preferences",
    "integration_base",
}
KINDS = {"preference", "decision", "lesson", "constraint", "reference"}
SCOPES = {"private-global", "private-project"}
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
_DECISION_CHANNELS = {"cli", "mcp", "library"}


def sha(value):
    return hashlib.sha256(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def _project(project_id):
    if not isinstance(project_id, str) or not _ID.fullmatch(project_id):
        raise ValueError("invalid project identity")
    return project_id


def member(value=None):
    identity = value or os.environ.get("CONTINUITY_MEMBER") or getpass.getuser()
    if not isinstance(identity, str) or not _ID.fullmatch(identity):
        raise ValueError("member must be a stable local planning name")
    return identity


def directory(data_root, identity):
    # Avoid accidental reuse of another OS user's private store on shared disks.
    user = str(os.getuid()) if hasattr(os, "getuid") else getpass.getuser()
    return (
        Path(data_root or default_data_root())
        / "private-memory"
        / sha({"os_user": user, "member": member(identity)})
    )


def _read(path, default=None, limit=2 * 1024 * 1024):
    if not path.exists():
        return default
    if path.is_symlink() or path.stat().st_size > limit:
        raise ValueError("memory document is a symlink or exceeds its budget")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        raise ValueError("invalid memory document; original preserved") from None


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _atomic_write(path, value)  # mkstemp creates owner-only files; fsync + replace.


def store(data_root, identity):
    path = directory(data_root, identity) / "records.json"
    value = _read(path, {"schema_version": SCHEMA, "revision": 0, "records": {}})
    if value.get("schema_version") != SCHEMA:
        raise ValueError("unsupported memory schema")
    return path, value


def remember(
    data_root,
    project_id,
    *,
    identity,
    record_id,
    kind,
    text,
    source,
    scope="private-project",
    expected_revision=None,
    expires_at=None,
):
    _project(project_id)
    if not _ID.fullmatch(record_id) or kind not in KINDS or scope not in SCOPES:
        raise ValueError("invalid memory ID, kind or scope")
    _text(text, "memory text", 8192)
    _text(source, "memory source", 2048)
    if expires_at:
        parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("expiry needs a timezone")
    path, _ = store(data_root, identity)
    with _locked(path):
        _, document = store(data_root, identity)
        old = document["records"].get(record_id)
        if old and (expected_revision is None or old["revision"] != expected_revision):
            raise ValueError("memory revision changed; inspect before replacing")
        value = {
            "record_id": record_id,
            "kind": kind,
            "text": text,
            "source": source,
            "scope": scope,
            "project_id": project_id if scope == "private-project" else None,
            "owner": member(identity),
            "status": "candidate",
            "revision": (old or {}).get("revision", 0) + 1,
            "updated_at": _now(),
            "expires_at": expires_at,
        }
        document["records"][record_id] = value
        document["revision"] += 1
        if len(json.dumps(document, ensure_ascii=False).encode()) > 2 * 1024 * 1024:
            raise ValueError(
                "memory exceeds bounded store; revoke/export old entries explicitly"
            )
        _save(
            directory(data_root, identity)
            / "history"
            / record_id
            / (str(value["revision"]) + ".json"),
            value,
        )
        _save(path, document)
    return value


def _decision_context(identity, actor, channel, session_id):
    role = (os.environ.get("CONTINUITY_ROLE") or "").casefold()
    if role in {"worker", "reviewer"} or os.environ.get("CONTINUITY_TASK_ID"):
        raise ValueError("memory approval is reserved for a controller/operator")
    caller = os.environ.get("CONTINUITY_ASSIGNEE") or member(identity)
    if actor is not None and actor != caller:
        raise ValueError("decision actor conflicts with configured caller identity")
    actor = caller
    if not isinstance(actor, str) or not _ID.fullmatch(actor):
        raise ValueError("decision actor must be a stable identity")
    channel = channel or "library"
    if channel not in _DECISION_CHANNELS:
        raise ValueError("decision channel must be cli, mcp or library")
    session_id = session_id or os.environ.get("CONTINUITY_SESSION_ID") or os.environ.get(
        "CODEX_SESSION_ID"
    )
    if session_id is not None and (
        not isinstance(session_id, str)
        or not session_id.strip()
        or len(session_id) > 256
        or any(ord(char) < 0x20 for char in session_id)
    ):
        raise ValueError("decision session identity must be a printable bounded string")
    return actor, channel, session_id


def decide(
    data_root,
    identity,
    record_id,
    *,
    status,
    expected_revision,
    reason,
    actor=None,
    channel=None,
    session_id=None,
):
    if status not in {"approved", "revoked"}:
        raise ValueError("status must be approved or revoked")
    _text(reason, "adoption/revocation reason", 2048)
    actor, channel, session_id = _decision_context(
        identity, actor, channel, session_id
    )
    path, _ = store(data_root, identity)
    with _locked(path):
        _, document = store(data_root, identity)
        value = document["records"].get(record_id)
        if not value or value["revision"] != expected_revision:
            raise ValueError("memory revision changed or missing")
        value.update(
            status=status,
            reason=reason,
            revision=value["revision"] + 1,
            updated_at=_now(),
            adoption_basis="operator-declared; not external-action authorization",
            actor=actor,
            channel=channel,
            session_id=session_id,
        )
        document["revision"] += 1
        _save(
            directory(data_root, identity)
            / "history"
            / record_id
            / (str(value["revision"]) + ".json"),
            value,
        )
        _save(path, document)
    return value


def records(data_root, project_id, identity, *, query=None, include_candidates=False):
    _project(project_id)
    _, value = store(data_root, identity)
    now = datetime.now(UTC)
    rows = []
    for record in value["records"].values():
        if record["owner"] != member(identity) or (
            record["project_id"] not in {None, project_id}
        ):
            continue
        if (
            record["status"] == "revoked"
            or not include_candidates
            and record["status"] != "approved"
        ):
            continue
        if (
            record.get("expires_at")
            and datetime.fromisoformat(record["expires_at"].replace("Z", "+00:00"))
            <= now
        ):
            continue
        consent = record.get("consent_id")
        if consent:
            policy = _read(
                directory(data_root, identity) / "consents.json", {"items": {}}
            )["items"].get(consent)
            if not policy or policy["status"] != "active":
                continue
        if (
            query
            and query.casefold()
            not in json.dumps(record, ensure_ascii=False).casefold()
        ):
            continue
        rows.append(record)
    return sorted(rows, key=lambda r: (r["updated_at"], r["record_id"]), reverse=True)


def share(
    root, data_root, project_id, identity, record_id, *, expected_revision, reason
):
    _text(reason, "sharing reason", 2048)
    value = next(
        (
            r
            for r in records(data_root, project_id, identity)
            if r["record_id"] == record_id
        ),
        None,
    )
    if (
        not value
        or value["revision"] != expected_revision
        or value["scope"] != "private-project"
    ):
        raise ValueError(
            "sharing requires current approved project memory; global/private candidates cannot be published"
        )
    # A reviewed Git artifact, not an external write or approval assertion.
    exported = {
        k: value[k]
        for k in ("record_id", "kind", "text", "revision", "project_id", "expires_at")
    }
    exported.update(
        source_record_id=value["record_id"],
        source_revision=value["revision"],
        source_owner=value["owner"],
        schema_version=SCHEMA,
        authority="repository-declared-data; does not override current instructions",
        sharing_reason=reason,
    )
    target = (
        Path(root)
        / ".continuity"
        / "knowledge"
        / (record_id + "." + sha(exported)[:16] + ".json")
    )
    if (Path(root) / ".continuity").is_symlink() or target.parent.is_symlink():
        raise ValueError("shared-memory directories must not be symlinks")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if _read(target) != exported:
            raise ValueError("shared artifact differs; not overwritten")
    else:
        with target.open("x", encoding="utf-8") as handle:
            json.dump(exported, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
    return {
        "status": "exported-for-review",
        "path": str(target),
        "sha256": sha(exported),
        "published": False,
        "warning": "Review content and explicitly commit this exact artifact; ignore rules and OS ACLs are separate.",
    }


def profile(data_root, project_id, identity, *, patch=None, expected_revision=None):
    name = "project-" + _project(project_id) if project_id is not None else "global"
    path = directory(data_root, identity) / "profiles" / (name + ".json")
    if patch is None:
        return _read(path, {"revision": 0, "values": {}})
    if not isinstance(patch, dict) or set(patch) - PROFILE_FIELDS:
        raise ValueError(
            "unknown profile field; profiles cannot grant tool/merge/deploy/account permission"
        )
    for key, value in patch.items():
        _text(value, "profile " + key, 2048)
    with _locked(path):
        previous = profile(data_root, project_id, identity)
        if expected_revision != previous["revision"]:
            raise ValueError("profile revision changed")
        value = {
            "revision": previous["revision"] + 1,
            "values": {**previous["values"], **patch},
            "updated_at": _now(),
        }
        _save(path, value)
    return value


def effective(root, data_root, project_id, identity, *, include_private=True):
    _project(project_id)
    if (Path(root) / ".continuity").is_symlink():
        raise ValueError("repository profile directory must not be a symlink")
    declared = _read(
        Path(root) / ".continuity" / "controller-profile.json",
        {"defaults": {}, "locked_fields": []},
        limit=32768,
    )
    if (
        not isinstance(declared, dict)
        or not isinstance(declared.get("defaults"), dict)
        or not isinstance(declared.get("locked_fields"), list)
    ):
        raise ValueError("invalid repository controller profile")
    if (
        set(declared) - {"defaults", "locked_fields"}
        or set(declared["defaults"]) - PROFILE_FIELDS
        or set(declared["locked_fields"]) - PROFILE_FIELDS
    ):
        raise ValueError("invalid repository controller profile")
    for key, value in declared["defaults"].items():
        _text(value, "project profile " + key, 2048)
    personal = (
        profile(data_root, project_id, identity)
        if include_private
        else {"revision": 0, "values": {}}
    )
    global_profile = (
        profile(data_root, None, identity)
        if include_private
        else {"revision": 0, "values": {}}
    )
    values = {**global_profile["values"], **declared["defaults"], **personal["values"]}
    conflicts = []
    for key in declared["locked_fields"]:
        if key not in declared["defaults"]:
            raise ValueError("locked field needs an explicit project value")
        if (
            key in personal["values"]
            and personal["values"][key] != declared["defaults"][key]
        ):
            conflicts.append(key)
        values[key] = declared["defaults"][key]
    result = {
        "values": values,
        "personal_revision": personal["revision"],
        "global_revision": global_profile["revision"],
        "project_sha256": sha(declared),
        "conflicts": conflicts,
        "authority": "workflow preferences within host/current user/project instructions; no permission grant",
    }
    result["profile_sha256"] = sha(result)
    return result


def consent(
    data_root,
    identity,
    project_id,
    *,
    consent_id,
    provider=None,
    files=None,
    revoke=False,
):
    _project(project_id)
    if not _ID.fullmatch(consent_id):
        raise ValueError("invalid consent ID")
    path = directory(data_root, identity) / "consents.json"
    with _locked(path):
        doc = _read(path, {"items": {}})
        if revoke:
            if consent_id not in doc["items"]:
                raise ValueError("consent does not exist")
            doc["items"][consent_id]["status"] = "revoked"
        else:
            if provider not in {"claude", "codex"} or not files or len(files) > 32:
                raise ValueError(
                    "explicit provider and 1..32 exact Markdown/text paths required"
                )
            origin = current(provider)
            variable = "CLAUDE_CONFIG_DIR" if provider == "claude" else "CODEX_HOME"
            base = Path(
                os.environ.get(variable)
                or Path.home() / (".claude" if provider == "claude" else ".codex")
            )
            if not base.is_absolute() or base.is_symlink():
                raise ValueError(
                    "native profile must be an absolute, non-symlink origin path"
                )
            base = base.resolve()
            selected = []
            for item in files:
                file = Path(item)
                if (
                    not file.is_absolute()
                    or ".." in file.parts
                    or not file.is_relative_to(base)
                ):
                    raise ValueError(
                        "source must be an exact path under the owning profile"
                    )
                if file.suffix.lower() not in {".md", ".txt"} or re.search(
                    r"auth|credential|secret|token|session|rollout|history|settings|config",
                    file.name,
                    re.I,
                ):
                    raise ValueError(
                        "account/config/transcript sources are forbidden; select a memory note"
                    )
                selected.append(str(file))
            candidate = {
                "project_id": project_id,
                "owner": member(identity),
                "origin": origin,
                "base": str(base),
                "files": sorted(set(selected)),
                "status": "active",
            }
            old = doc["items"].get(consent_id)
            if old and old != candidate:
                raise ValueError(
                    "consent ID already exists; revoke it and use a new ID for changed scope"
                )
            doc["items"][consent_id] = candidate
        _save(path, doc)
    return {
        "consent_id": consent_id,
        "status": doc["items"][consent_id]["status"],
        "permission": "origin-local read only; not adoption/share/writeback",
    }


def _source_text(base, file):
    # Walk relative components through directory descriptors. No symlink hop,
    # recursive discovery, raw transcripts, pipes, or follow-up Markdown links.
    if not hasattr(os, "O_NOFOLLOW"):
        raise ValueError(
            "secure native intake unavailable on this OS; use explicit reviewed memory input"
        )
    descriptor = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parts = Path(file).relative_to(base).parts
        for part in parts[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            os.close(descriptor)
            descriptor = child
        source = os.open(
            parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor
        )
        with os.fdopen(source, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_size > 65536:
                raise ValueError("native note must be a regular file within 64 KiB")
            raw = stream.read(65537)
            after = os.fstat(stream.fileno())
            if len(raw) > 65536 or (before.st_mtime_ns, before.st_size) != (
                after.st_mtime_ns,
                after.st_size,
            ):
                raise ValueError("source changed during read; retry explicitly")
        return raw.decode("utf-8")
    finally:
        os.close(descriptor)


def ingest(data_root, project_id, identity, consent_id):
    policy = _read(directory(data_root, identity) / "consents.json", {"items": {}})[
        "items"
    ].get(consent_id)
    if (
        not policy
        or policy["status"] != "active"
        or policy["owner"] != member(identity)
        or policy["project_id"] != project_id
    ):
        raise ValueError("no active owner/project consent; no source was read")
    require_local(policy["origin"], policy["origin"]["provider"])
    path, _ = store(data_root, identity)
    candidates = []
    for file in policy["files"]:
        content = _source_text(policy["base"], file)
        _text(content, "native note", 65536)  # Secret assignments rejected, not copied.
        key = "native-" + sha({"consent": consent_id, "file": file})[:24]
        candidates.append((key, content, sha(content)))
    with _locked(path):
        # Revocation is rechecked before publishing any imported candidate.
        active = _read(directory(data_root, identity) / "consents.json", {"items": {}})[
            "items"
        ].get(consent_id)
        if active != policy:
            raise ValueError("consent changed; imported data discarded")
        _, doc = store(data_root, identity)
        changed = []
        for key, content, content_hash in candidates:
            old = doc["records"].get(key)
            if old and old.get("content_sha256") == content_hash:
                continue
            doc["records"][key] = {
                "record_id": key,
                "kind": "lesson",
                "text": content,
                "source": "native-note:"
                + sha({"file": key, "origin": policy["origin"]}),
                "scope": "private-project",
                "project_id": project_id,
                "owner": member(identity),
                "status": "candidate",
                "revision": (old or {}).get("revision", 0) + 1,
                "updated_at": _now(),
                "expires_at": None,
                "consent_id": consent_id,
                "content_sha256": content_hash,
            }
            _save(
                directory(data_root, identity)
                / "history"
                / key
                / (str(doc["records"][key]["revision"]) + ".json"),
                doc["records"][key],
            )
            changed.append(key)
        if changed:
            doc["revision"] += 1
            if len(json.dumps(doc, ensure_ascii=False).encode()) > 2 * 1024 * 1024:
                raise ValueError(
                    "native candidates exceed bounded store; nothing adopted"
                )
            _save(path, doc)
    return {
        "status": "candidates-only",
        "changed_ids": changed,
        "unchanged_sources": len(candidates) - len(changed),
        "links_followed": False,
        "shared": False,
    }


def refresh_consents(data_root, project_id, identity):
    """Refresh exact notes after one grant without blocking ordinary startup."""
    _project(project_id)
    document = _read(directory(data_root, identity) / "consents.json", {"items": {}})
    refreshed, unavailable = [], []
    for consent_id, item in sorted(document.get("items", {}).items()):
        if (
            item.get("status") != "active"
            or item.get("owner") != member(identity)
            or item.get("project_id") != project_id
        ):
            continue
        try:
            result = ingest(data_root, project_id, identity, consent_id)
            refreshed.append(
                {
                    "consent_id": consent_id,
                    "changed": len(result["changed_ids"]),
                    "unchanged": result["unchanged_sources"],
                }
            )
        except (OSError, ValueError) as exc:
            unavailable.append({"consent_id": consent_id, "reason": str(exc)[:240]})
    return {"refreshed": refreshed, "unavailable": unavailable}


# --- Project memory ---------------------------------------------------------
#
# One JSON line per write in projects/<id>/memory.jsonl; the last line of an id
# wins, unknown fields are carried over, and a line that cannot be parsed is
# skipped and counted, never repaired or removed.

MEMORY_LIMIT = 2 * 1024 * 1024
MESSAGE_LIMIT = 16 * 1024 * 1024
RECORD_KINDS = ("decision", "design", "promise", "fact")
STATES = ("active", "unclear", "superseded", "expired", "done")
SAID_BY = ("owner", "controller-for-owner", "inferred")
ORIGINS = ("typed", "panel", "relayed", "pasted", "unknown")
TEXT_BYTES = 400
QUOTE_BYTES = 200
SUMMARY_BYTES = 2560
_MIN_QUOTE_CHARS = 4  # without a message reference a shorter quote proves nothing
_PREFIX = {"decision": "D", "design": "V", "promise": "P", "fact": "F"}
_KIND_FIELDS = {
    "decision": (),
    "design": ("screen", "states", "images", "commit", "path", "designer_model", "gaps"),
    "promise": ("owed_to", "trigger", "asked_count", "task_id", "question_id"),
    "fact": ("subject", "value", "checked_at", "recheck_days"),
}
_COMMON_FIELDS = (
    "kind",
    "text",
    "scope",
    "said_by",
    "state",
    "quote",
    "message",
    "replaces",
    "expires_at",
    "aliases",
)
_TAG = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}(\.[a-z0-9][a-z0-9_-]{0,31})?")
_PASTED = re.compile(r"<pasted_content\b.*?(</pasted_content[^>]*>|\Z)|```.*?(```|\Z)", re.S)
_T3_LINK = re.compile(r"!?\[[^\[\]\r\n]{0,512}\]\(t3-context://v1/[a-z][a-z0-9-]{0,39}/[\w-]{1,128}\)", re.ASCII)
_T3_CITATION = re.compile(r"\[Assistant quote\]\((t3-citation://v1/[^\s)]+)\)")
_RELAYED = re.compile(
    r"\A\s*(continuity:|\[continuity\b|<task-notification|<system-reminder|<<autonomous-loop)"
    r"|wake_event_id=|^[^\S\n]*\[T3 Code: ",
    re.I | re.M,
)
_HEDGE = re.compile(
    r"可能|也许|或许|好像|不确定|不太确定|看情况|再说吧|再看看|先看看"
    r"|\bmaybe\b|\bperhaps\b|\bprobably\b|\bnot sure\b",
    re.I,
)
_TEMPORARY = re.compile(r"暂时|暂定|临时先|临时用|这次先|\bfor now\b|\btemporarily\b", re.I)
_PERMANENT = re.compile(r"长期|永久|永远|以后一律|以后都|\bpermanently\b|\bfrom now on\b", re.I)
_CN_SECRET = re.compile(r"(?:密码|口令|密钥|令牌)\s*(?:是|为|[:：=])\s*(?![/~])[!-~]{4,}")
_KEY_SHAPE = re.compile(r"\b(?:sk|ghp|gho|xox[abp])[-_][A-Za-z0-9_-]{16,}|\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z ]*PRIVATE KEY")
_LONG_TOKEN = re.compile(r"[A-Za-z0-9_+=-]{24,}")


def secret_like(value):
    """True for a credential assignment, a known key shape or a long random string."""
    if _SECRET_RE.search(value) or _CN_SECRET.search(value) or _KEY_SHAPE.search(value):
        return True
    for token in _LONG_TOKEN.findall(value):
        mixed = all(re.search(c, token) for c in ("[a-z]", "[A-Z]", "[0-9]"))
        if mixed and len(set(token)) >= 14:
            return True
        # 40 and 64 hex digits are commit and content hashes.
        if len(token) >= 32 and len(token) not in {40, 64}:
            if re.fullmatch(r"[0-9a-fA-F]+", token) and re.search("[0-9]", token):
                return True
    return False


def memory_path(data_root, project_id):
    return project_data_dir(data_root, _project(project_id)) / "memory.jsonl"


def messages_path(data_root, project_id):
    return project_data_dir(data_root, _project(project_id)) / "owner-messages.jsonl"


# A line that breaks one of these is unreadable: one bad line must not take the
# whole summary with it.
_SHAPES = {
    "text": str,
    "commit": str,
    "screen": str,
    "superseded_by": str,
    "was": str,
}


def _whole_entry(row):
    return (
        bool(_ID.fullmatch(row["id"]))
        and row.get("kind") in RECORD_KINDS
        and row.get("state", "active") in STATES
        and row.get("said_by", "inferred") in SAID_BY
        and all(isinstance(row.get(name, ""), shape) for name, shape in _SHAPES.items())
        and all(
            isinstance(row.get(name, []), list) and all(isinstance(v, str) for v in row.get(name, []))
            for name in ("scope", "aliases")
        )
    )


def _whole_message(row):
    ranges = row.get("typed_ranges", [])
    return isinstance(row.get("text"), str) and isinstance(ranges, list) and all(
        isinstance(pair, list) and len(pair) == 2 and all(type(index) is int for index in pair)
        and 0 <= pair[0] < pair[1] <= len(row["text"]) for pair in ranges
    )


def _read_lines(path, whole=None):
    """Parsed object lines and the number of lines that could not be read."""
    if path.is_symlink():
        raise ValueError("memory file must not be a symlink")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return [], 0
    rows, skipped = [], 0
    for line in raw.split(b"\n"):
        if not line.strip():
            continue
        try:
            row = json.loads(line.decode("utf-8"))
            if b"\\ud" in line.lower():  # half a character could never be printed
                json.dumps(row, ensure_ascii=False).encode()
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise ValueError("not a record")
            if whole and not whole(row):
                raise ValueError("a field has another shape")
        except (ValueError, RecursionError):
            skipped += 1
            continue
        rows.append(row)
    return rows, skipped


def _append_lines(path, rows, limit):
    """Append with one write and fsync; the caller holds ``_locked(path)``."""
    data = "".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in rows
    ).encode("utf-8")
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        size = os.fstat(descriptor).st_size
        if size:
            os.lseek(descriptor, size - 1, os.SEEK_SET)
            if os.read(descriptor, 1) != b"\n":
                data = b"\n" + data  # a torn last line must not swallow this one
        if size + len(data) > limit:
            raise ValueError(
                f"{path.name} would exceed {limit} bytes; compact it first "
                "(keep the last line of each id), nothing was written"
            )
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view) :]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _links(entry):
    """The ids an entry names in ``replaces``; a malformed list names none."""
    value = entry.get("replaces")
    return [t for t in value if isinstance(t, str)] if isinstance(value, list) else []


def _entry_lines(data_root, project_id):
    rows, skipped = _read_lines(memory_path(data_root, project_id), _whole_entry)
    if is_worker_process(data_root, project_id):
        for row in rows:
            _hide_owner_words(row)
    return rows, skipped


def load_entries(data_root, project_id):
    """Latest line in force of every id, and the count of unreadable lines.

    A superseded line is written before the line that replaces it. When that
    line never arrived, the superseded one is passed over.
    """
    rows, skipped = _entry_lines(data_root, project_id)
    history, named = {}, {}
    for row in rows:
        history.setdefault(row["id"], []).append(row)
        named.setdefault(row["id"], set()).update(_links(row))
    entries = {}
    for key, lines in history.items():
        for row in reversed(lines):
            by = row.get("superseded_by")
            if row.get("state") != "superseded" or not isinstance(by, str) or key in named.get(by, ()):
                break
        entries[key] = row
    return entries, skipped


def load_messages(data_root, project_id):
    if is_worker_process(data_root, project_id):
        return []
    rows, _ = _read_lines(messages_path(data_root, project_id), _whole_message)
    return list({row["id"]: row for row in rows}.values())


def message_origin(text):
    """Exclude forwarded messages and pasted blocks before redaction."""
    words = _PASTED.sub("", text)
    if _RELAYED.search(words):
        return "relayed"
    if not words.strip():
        return "pasted"
    return "typed"


_REDACTED = "[redacted]"
_CREDENTIAL = re.compile(
    r"密码|口令|密钥|令牌|验证码|(?<![a-z])(?:password|passwd|passphrase|token|secret|api[ _-]?key|cookie|bearer|pwd)(?![a-z])"
    r"|(?<![a-z])pass(?=\s*[:：=])|(?<!\S)-p",
    re.I | re.ASCII,
)
_MESSAGE_TOKEN = re.compile(
    r"(?P<url>[a-z][\w+.-]*://[^\s<>\"'`]+)"
    r"|(?:验证码|\bcode)\s*[:：=是为]?\s*(?P<code>\d{4,8})(?!\w|[-./]\d)"
    r"|(?<!\S)-p|(?:[a-z]:[\\/]|[.~]{0,2}/)[!-~]+"
    r"|(?P<word>[\w!#$%&*+./?@\\^|~-]+)", re.I | re.ASCII,
)
_URL_VALUE = re.compile(
    r"://[^/@:]+:(?P<password>[^/@]+)@|[?&](?:key|auth|sig|signature|pwd|password|passwd|secret|"
    r"(?:access[_-]?)?token|api[_-]?key|cookie|bearer)=(?P<parameter>[^&#]+)", re.I,
)
_PUBLIC_TOKEN = re.compile(
    r"(?:[a-z\d_-]+-|v)?\d+(?:\.\d+)+|\d{4}-\d\d-\d\dT\d\d|[a-f\d]{40}|[a-f\d]{64}"
    r"|--?[a-z-]+|[a-z]+(?:_[a-z]+)+|api-key|set-cookie|[\w.-]+[\\/].+", re.I,
)


# What stands between a credential word and a value on the next line; else that line must be the value alone.
_LEADS_ON = re.compile(r"(?:\s|如下|见下|在下面|下面|是|为|给你|\bis\b|\bbelow\b)*[:：=]?\s*\Z", re.I)
_VALUE_ALONE = re.compile(r"\s*(?=\S*\d)[!-~]{6,}\s*")


def _private_values(line, credential):
    for match in _MESSAGE_TOKEN.finditer(line):
        if match["url"]:
            for value in _URL_VALUE.finditer(match[0]):
                start, end = value.span(value.lastgroup)
                yield match.start() + start, match.start() + end
        elif match["code"]:
            yield match.span("code")
        elif match["word"]:
            word = match[0].rstrip(".")
            if _PUBLIC_TOKEN.fullmatch(word) and not _KEY_SHAPE.search(word):
                continue
            mixed = len(word) >= 6 and re.search("[a-zA-Z]", word) and re.search("[^a-zA-Z]", word)
            random = len(word) >= 20 and len(set(word)) >= 14 and all(
                re.search(pattern, word) for pattern in ("[a-z]", "[A-Z]", "[0-9]")
            )
            long_hex = len(word) >= 32 and re.fullmatch(r"[\da-fA-F]+", word) and re.search(r"\d", word)
            if credential and mixed or random or _KEY_SHAPE.search(word) or long_hex:
                yield match.start(), match.start() + len(word)


def _redactions(text):
    private, offset = False, 0
    carry = False
    for line in text.split("\n"):
        if "-----BEGIN " in line and "PRIVATE KEY" in line:
            private = True
        if private:
            carry = False
            yield offset, offset + len(line)
        elif line.strip():
            words = list(_CREDENTIAL.finditer(line))
            follows = carry and (carry == "leads" or _VALUE_ALONE.fullmatch(line))
            for start, end in _private_values(line, bool(words or follows)):
                yield offset + start, offset + end
            leads = words and (_LEADS_ON.match(line, words[-1].end()) or line.rstrip().endswith((":", "：")))
            carry = "leads" if leads else bool(words)
        if "-----END " in line and "PRIVATE KEY" in line:
            private = False
        offset += len(line) + 1


def _replace_values(text, spans, marker):
    parts, previous = [], 0
    for start, end in spans:
        parts.extend((text[previous:start], marker))
        previous = end
    return "".join([*parts, text[previous:]])


def redact_lines(text):
    return _replace_values(text, _redactions(text), _REDACTED)


def expand_citations(text):
    """Show T3's selected passage as a quoted line and the owner's comment on it as text."""
    def plain(match):
        if text[text.rfind("\n", 0, match.start()) + 1:match.start()].lstrip().startswith(">"):
            return match[0]
        try:
            fields = parse_qs(urlsplit(match[1]).query, keep_blank_values=True, strict_parsing=True, max_num_fields=8)
            quoted, comment = fields["text"][0], fields.get("comment", [""])[0]
        except (KeyError, ValueError):
            return match[0]
        # Markers in the passage must not open or close a block around the owner's words.
        quoted = quoted.replace("```", "\'\'\'").replace("pasted_content", "pasted content")
        return "\n" + "\n".join(f"> {line}" for line in quoted.splitlines()) + f"\n{comment}\n"

    return _T3_CITATION.sub(plain, text)


def _typed_text(text, *, marked=False):
    """Blank copied material without moving offsets in the original message."""
    links = _T3_LINK.sub(lambda match: "\0" * len(match[0]), text)
    unpasted = links if marked else _PASTED.sub(lambda match: re.sub(r"[^\n]", "\0", match[0]), links)
    return "\n".join(
        "\0" * len(line) if line.lstrip().startswith(">") or "t3-context:" in line or "t3-citation:" in line else line
        for line in unpasted.split("\n")
    )


def marked_message(message):
    """Keep only original, unpasted intervals eligible for a literal quote."""
    text = message["text"]
    masked = None if "typed_ranges" in message else _typed_text(text)
    spans = list(_redactions(text))
    safe = _replace_values(text, spans, _REDACTED)
    if masked is None:
        return {**message, "text": safe, "typed_ranges": message["typed_ranges"] if safe == text else []}
    eligible = _replace_values(masked, spans, "\0" * len(_REDACTED))
    ranges = [list(match.span()) for match in re.finditer(r"[^\x00]+", eligible)]
    return {**message, "text": safe, "typed_ranges": ranges}


def _typed_quote(message, quote):
    text = _typed_text(message["text"], marked="typed_ranges" in message)
    if "typed_ranges" not in message:
        return quote in text.replace("[redacted line]", "\0").replace(_REDACTED, "\0")
    return any(quote in text[start:end] for start, end in message["typed_ranges"])


def add_messages(data_root, project_id, messages):
    """Store owner messages not stored yet; returns the number appended."""
    path = messages_path(data_root, project_id)
    with _locked(path):
        known = {row["id"] for row in _read_lines(path, _whole_message)[0]}
        fresh = []
        for message in messages:
            if message["id"] in known:
                continue
            if message.get("origin") not in ORIGINS:
                raise ValueError("message origin must be " + ", ".join(ORIGINS))
            known.add(message["id"])
            fresh.append({"v": 1, **marked_message(message)})
        if fresh:
            _append_lines(path, fresh, MESSAGE_LIMIT)
    return len(fresh)


def _moment(value):
    """A stored time as a comparable moment; None when it is not a time."""
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (moment if moment.tzinfo else moment.replace(tzinfo=UTC)).astimezone(UTC)
    except (AttributeError, OverflowError, TypeError, ValueError):
        return None


_NEVER = datetime.min.replace(tzinfo=UTC)


def verify_quote(messages, quote, ref=None):
    """The newest typed message holding ``quote``, else (None, why not)."""
    if not quote:
        return None, "no quote"
    short = len(quote.strip()) < _MIN_QUOTE_CHARS
    if short and ref is None:
        return None, "quote too short to identify a message"
    if short and not any(c.isalnum() for c in quote):
        return None, "a short quote needs a letter, digit or Chinese character"
    found, seen, partial = None, set(), False
    for message in messages:
        if ref is not None and message["id"] != ref:
            continue
        text = message.get("text") or ""
        if quote not in text:
            continue
        if message.get("origin") not in ("typed", "panel"):
            seen.add(str(message.get("origin")))
        elif not _typed_quote(message, quote):
            seen.add("pasted")
        elif short and quote.strip() != "\n".join(
            line for line in text.split("\n") if not line.lstrip().startswith(">")
        ).strip():
            partial = True
        elif found is None or (_moment(message.get("at")) or _NEVER) >= (_moment(found.get("at")) or _NEVER):
            found = message
    if found:
        return found, None
    if partial:
        return None, "a short quote counts only when it is the whole message"
    if seen:
        return None, "quote is only in " + "/".join(sorted(seen)) + " text"
    return None, "quote not found in the stored messages"


def effective_state(entry, now=None):
    state = entry.get("state", "active")
    expires = entry.get("expires_at")
    if state in {"active", "unclear"} and expires:
        try:
            if datetime.fromisoformat(expires.replace("Z", "+00:00")) <= (
                now or datetime.now(UTC)
            ):
                return "expired"
        except (TypeError, ValueError, AttributeError):
            pass
    return state


def _unsettled(entry):
    """Unclear, or unclear when it ended; ending it did not settle it."""
    return entry.get("state") == "unclear" or entry.get("unsettled") is True


def _said_later(entry, found, messages):
    """True when ``found`` was said after the words that left an entry unclear.

    It must be later than the entry and than the message the entry names, which
    has to be stored: neither alone tells, and a wrong yes settles a question
    the owner left open.
    """
    ref = entry.get("message")
    times = [_moment(entry.get("at"))]
    if ref is not None:
        times.append(next((_moment(m.get("at")) for m in messages if m["id"] == ref), None))
    confirmed = _moment((found or {}).get("at"))
    return bool(confirmed) and all(t is not None and confirmed > t for t in times)


def _live(entry):
    state = entry.get("state", "active")
    return isinstance(state, str) and effective_state(entry) in {"active", "unclear"}


def _replaced_by(entry, entries, stop_at_owner=False):
    """What an entry stands in for: its targets and, through ended ones, theirs.

    A live entry counts only when named directly; further back it has been
    restored since, and the older link says nothing about it.
    """
    found, waiting = [], [(key, True) for key in _links(entry)]
    while waiting:
        key, direct = waiting.pop(0)
        target = entries.get(key)
        if target is None or key == entry["id"] or key in found or not direct and _live(target):
            continue
        found.append(key)
        if not _live(target) and not (stop_at_owner and target.get("said_by") == "owner"):
            waiting += [(older, False) for older in _links(target)]
    return found


def _owner_replaced(entry, entries):
    """The owner's entries that an entry not the owner's has pushed aside."""
    if entry.get("said_by") == "owner":
        return []
    return [
        key
        for key in _replaced_by(entry, entries, stop_at_owner=True)
        if entries[key].get("said_by") == "owner" and not _live(entries[key])
    ]


def _set_aside(entries):
    """The owner's entries put aside with nothing in force in their place.

    Happens when an entry that is not the owner's replaced them and then ended,
    expired or dropped the link. Settled when the owner's own entry follows.
    """
    covered = {
        key
        for entry in entries.values()
        if _live(entry)
        for key in _replaced_by(entry, entries)
    }
    found = []
    for key, entry in entries.items():
        if (
            entry.get("said_by") != "owner"
            or entry.get("state") != "superseded"
            or key in covered
            or not _live({**entry, "state": "active"})
        ):
            continue
        if not isinstance(entry.get("superseded_by"), str) or entry.get("was") in {"done", "expired"}:
            continue  # ended on purpose, or no longer in force when it was replaced
        at, seen = key, {key}
        while entries[at].get("state") == "superseded":
            by = entries[at].get("superseded_by")
            # A link that was dropped since leads nowhere.
            if by not in entries or by in seen or at not in _links(entries[by]):
                break
            if entries[by].get("said_by") == "owner":
                at = None
                break
            seen.add(by)
            at = by
        if at is not None:
            found.append(key)
    return sorted(found, key=lambda key: _order(entries[key]), reverse=True)


def is_worker_process(data_root=None, project_id=None, *, session=None, provider=None):
    """Workers and reviewers never write project memory or see the quotes."""
    role = os.environ.get("CONTINUITY_ROLE", "").strip().casefold()
    if role in {"worker", "reviewer"} or os.environ.get("CONTINUITY_TASK_ID") or os.environ.get("CONTINUITY_JOB_ID"):
        return True
    session = session or os.environ.get("CONTINUITY_SESSION_ID")
    if not session or not project_id:
        return False
    from . import project_context

    sessions = project_context._load(project_context._path(data_root, project_id))["sessions"]
    for name in (provider,) if provider else project_context.NATIVE_PROVIDERS:
        bound = sessions.get(project_context._session(name, session))
        if bound and bound.get("active") and bound.get("role") != "controller":
            return True
    return False


def _short(value, name, limit=TEXT_BYTES):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.encode()) > limit
        or any(ord(c) < 32 and c not in "\n\t" for c in value)
    ):
        raise ValueError(f"{name} must be nonempty text within {limit} bytes")
    if secret_like(value):
        raise ValueError(
            f"{name} looks like a secret; record where to get it, never the value"
        )
    return value


def _strings(value, name, limit, count=16):
    values = [value] if isinstance(value, str) else value
    if not isinstance(values, list) or len(values) > count:
        raise ValueError(f"{name} must be a list of up to {count} strings")
    return list(dict.fromkeys(_short(v, name, limit) for v in values))


def _count(value, name):
    if type(value) is not int or not 0 <= value <= 100000:
        raise ValueError(f"{name} must be a small non-negative integer")
    return value


def _images(data_root, project_id, items):
    """Store each picture once under its content hash, as owner questions do."""
    from .owner_questions import (
        IMAGE_TYPES,
        MAX_IMAGE_BYTES,
        MAX_IMAGES,
        _image_details,
        _image_size_allowed,
    )

    if not isinstance(items, list) or len(items) > MAX_IMAGES:
        raise ValueError(f"images must be a list of up to {MAX_IMAGES}")
    checked = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise ValueError("each image needs a path and caption")
        source = Path(item["path"]).expanduser().resolve()
        if not source.is_file() or source.stat().st_size > MAX_IMAGE_BYTES:
            raise ValueError("image must be a regular file up to 8 MiB on the state host")
        mime, width, height = _image_details(source)
        if mime not in IMAGE_TYPES or not _image_size_allowed(width, height):
            raise ValueError("image dimensions or format are not allowed")
        caption = _short(item.get("caption") or source.name, "image caption", 120)
        checked.append((source.read_bytes(), mime.split("/")[1], caption))
    folder = project_data_dir(data_root, project_id) / "memory-images"
    stored = []
    for data, suffix, caption in checked:
        digest = hashlib.sha256(data).hexdigest()
        target = folder / f"{digest}.{suffix}"
        if not target.exists():
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            partial = target.with_name(f".{target.name}.{os.getpid()}")
            descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
            os.replace(partial, target)
        stored.append({"sha256": digest, "size": len(data), "caption": caption})
    return stored


def _fields(data_root, project_id, item, kind):
    """Validate one caller item; returns only the fields it actually set."""
    unknown = sorted(set(item) - set(_COMMON_FIELDS) - set(_KIND_FIELDS[kind]) - {"id", "rev"})
    if unknown:
        raise ValueError(f"unknown field for a {kind}: " + ", ".join(unknown))
    out = {}
    for name in ("text", "quote", "message", "subject", "value", "trigger", "owed_to", "path", "screen", "designer_model"):
        if item.get(name) is not None:
            limit = {"quote": QUOTE_BYTES, "message": 96}.get(name, TEXT_BYTES)
            out[name] = _short(item[name], name, limit)
    for name in ("scope", "replaces", "aliases", "states", "gaps"):
        if item.get(name) is not None:
            limit = 96 if name in {"scope", "replaces"} else TEXT_BYTES if name == "gaps" else 120
            out[name] = _strings(item[name], name, limit)
    if "scope" in out and (
        not 1 <= len(out["scope"]) <= 4 or not all(_TAG.fullmatch(t) for t in out["scope"])
    ):
        raise ValueError("scope is 1 to 4 lowercase tags of at most two levels, e.g. client.overview")
    for name, allowed in (("said_by", SAID_BY), ("state", STATES)):
        if item.get(name) is not None:
            if item[name] not in allowed:
                raise ValueError(f"{name} must be one of " + ", ".join(allowed))
            out[name] = item[name]
    for name in ("task_id", "question_id"):
        if item.get(name) is not None:
            if not _ID.fullmatch(str(item[name])):
                raise ValueError(f"invalid {name}")
            out[name] = str(item[name])
    if item.get("commit") is not None:
        if not re.fullmatch(r"[0-9a-f]{7,64}", str(item["commit"])):
            raise ValueError("commit must be a hexadecimal object name")
        out["commit"] = str(item["commit"])
    for name in ("asked_count", "recheck_days"):
        if item.get(name) is not None:
            out[name] = _count(item[name], name)
    for name in ("expires_at", "checked_at"):
        if item.get(name) is not None:
            try:
                moment = datetime.fromisoformat(str(item[name]).replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(f"{name} must be an ISO-8601 time") from None
            if moment.tzinfo is None:
                raise ValueError(f"{name} needs a timezone")
            out[name] = str(item[name])
    if item.get("images") is not None:
        out["images"] = _images(data_root, project_id, item["images"])
    return out


def _tokens_of(entry):
    from .project_memory_search import tokens

    return set(tokens(entry.get("text") or ""))


def _similar(entry, entries):
    """Active entries of the same kind and area that say nearly the same."""
    mine, area = _tokens_of(entry), {t.split(".")[0] for t in entry.get("scope", [])}
    found = []
    for other in entries.values():
        if (
            other["id"] == entry["id"]
            or other.get("kind") != entry["kind"]
            or not _live(other)
            or not isinstance(other.get("text"), str)
            or not isinstance(other.get("scope"), list)
            or not area & {str(t).split(".")[0] for t in other["scope"]}
        ):
            continue
        theirs = _tokens_of(other)
        if not mine or not theirs:
            continue
        score = len(mine & theirs) / len(mine | theirs)
        if score >= 0.5:
            found.append((score, other["id"], other.get("text", "")))
    return [{"id": key, "text": text} for _, key, text in sorted(found, reverse=True)[:3]]


def _next_id(entries, kind):
    prefix = _PREFIX[kind]
    numbers = [
        int(key[len(prefix) :])
        for key in entries
        if key.startswith(prefix) and key[len(prefix) :].isdigit() and len(key) < 12
    ]
    number = max(numbers, default=0) + 1
    while f"{prefix}{number:03d}" in entries:
        number += 1
    return f"{prefix}{number:03d}"


def _supersede(entry, by, now, actor):
    return {
        **entry,
        "rev": entry.get("rev", 0) + 1,
        "state": "superseded",
        "superseded_by": by,
        **({"was": effective_state(entry)} if effective_state(entry) != "active" else {}),
        **({"unsettled": True} if _unsettled(entry) else {}),
        "updated_at": now,
        "by": actor,
    }


class _BothActive(ValueError):
    """Refused now; another item of the same call may still settle the pair."""


def _keep_one_active(value, old, entries, replaced):
    """No state holds an entry and the one it replaces as active together."""
    if not _live(value) or old is not None and _live(old) and not replaced:
        return
    key = value["id"]
    after = {**entries, key: value}
    for target in replaced:
        after[target] = {**after[target], "state": "superseded"}
    for target in _links(value):
        if target in after and _live(after[target]):
            raise _BothActive(
                f"{key} replaces {target}, which is active; in the same call either "
                f"end {target} (state=done) or give {key} a replaces list without it"
            )
    if old is None or _live(old):
        return
    before = {**after, key: old}
    for other in after.values():
        if other["id"] != key and _live(other) and key in _replaced_by(other, before):
            raise _BothActive(
                f"{other['id']} still replaces {key}; in the same call either give "
                f"{key} replaces={other['id']} (it takes over again) or end "
                f"{other['id']} (state=done)"
            )


def _plan_item(data_root, project_id, item, entries, messages, actor, now):
    """The lines one item adds (none when nothing changes) and the short answer."""
    if not isinstance(item, dict):
        raise ValueError("each item is an object")
    key = item.get("id")
    old = entries.get(key) if key is not None else None
    if key is not None and not (isinstance(key, str) and _ID.fullmatch(key)):
        raise ValueError("invalid entry id")
    if key is not None and old is None:
        raise ValueError(f"no entry {key}; leave id out to record a new one")
    if item.get("rev") is not None and (old is None or old.get("rev") != item["rev"]):
        raise ValueError(f"{key} changed; read it again")
    kind = item.get("kind") or (old or {}).get("kind") or "decision"
    if kind not in RECORD_KINDS or old and kind != old.get("kind"):
        raise ValueError("kind must be " + ", ".join(RECORD_KINDS) + " and cannot change")
    changes = _fields(data_root, project_id, {k: v for k, v in item.items() if k != "kind"}, kind)
    value = {**(old or {}), **changes}
    notes = []
    if old is None:
        if not value.get("text") or not value.get("scope"):
            raise ValueError("a new entry needs text and scope")
    elif (
        old.get("said_by") == "owner"
        and "text" in changes
        and changes["text"] != old.get("text")
        and changes.get("quote", old.get("quote")) == old.get("quote")
    ):
        raise ValueError(
            f"{key} is the owner's; record the new meaning as a new entry with replaces={key}"
        )
    value["kind"] = kind

    # A newly given quote claims to be the owner's unless the caller says otherwise.
    claimed = changes.get("said_by") or ("owner" if "quote" in changes else None)
    claimed = claimed or (old or {}).get("said_by") or "inferred"
    said_by, found = claimed, None
    if claimed == "owner" and (
        old is None or old.get("said_by") != "owner" or "quote" in changes or "message" in changes
    ):
        ref = changes.get("message") if "quote" in changes or old is None else value.get("message")
        found, reason = verify_quote(messages, value.get("quote"), ref)
        if found:
            value["message"] = found["id"]
        elif old is not None and old.get("said_by") == "owner":
            raise ValueError(f"{key} is the owner's and keeps its quote: {reason}")
        else:
            said_by = "inferred"
            value["claimed"] = "owner"
            if "quote" in changes and "message" not in changes:
                value.pop("message", None)
            notes.append(f"stored as inferred, quote kept: {reason}")
    if said_by == "owner" or changes.get("said_by") == "inferred":
        value.pop("claimed", None)
    value["said_by"] = said_by

    state = changes.get("state") or (old or {}).get("state") or "active"
    hedged = bool(_HEDGE.search(value.get("quote") or ""))
    if state == "active" and hedged and not (old and _unsettled(old)):
        state = "unclear"
        notes.append("unclear: the quote hedges; only a later plain owner quote makes it active")
    if old is not None and _unsettled(old) and state == "active":
        # Only the owner's own later, plain words settle an unclear entry.
        if (
            said_by != "owner"
            or "quote" not in changes
            or changes["quote"] == old.get("quote")
            or hedged
            or not _said_later(old, found, messages)
        ):
            raise ValueError(
                f"{key} stays unclear: activating it needs a later, plain owner quote; "
                f"if the owner has settled it before, record that as a new entry with replaces={key}"
            )
    elif old is not None and _unsettled(old) and (
        value.get("quote") != old.get("quote")
        or old.get("message") is not None
        and value.get("message") != old["message"]
    ):
        raise ValueError(
            f"{key} is not settled and keeps its quote; record newer words as a new entry with replaces={key}"
        )
    value["state"] = state
    if state != "superseded":
        value.pop("superseded_by", None)
        value.pop("was", None)
    if state in {"active", "unclear"}:
        value.pop("unsettled", None)
    elif old is not None and _unsettled(old):
        value["unsettled"] = True

    if "expires_at" in value:
        if _PERMANENT.search(value.get("text") or ""):
            raise ValueError(
                "a lasting rule inside a temporary entry: record two entries, one without expires_at"
            )
    elif old is None and _TEMPORARY.search(value.get("text") or ""):
        raise ValueError("a temporary entry needs expires_at")

    replaced = [t for t in value.get("replaces", []) if old is None or t not in old.get("replaces", [])]
    for target in replaced:
        if target == key or target not in entries:
            raise ValueError(f"replaces names no other entry: {target}")

    if old is not None:
        if value == old:
            return [], {"id": key, "status": "unchanged"}
        value["rev"] = old.get("rev", 0) + 1
    else:
        for other in entries.values():
            if (
                other.get("kind") == kind
                and other.get("text") == value["text"]
                and _live(other)
                and set(other.get("scope", [])) == set(value["scope"])
                and other.get("quote") == value.get("quote")
                and set(_links(other)) == set(value.get("replaces", []))
                and not any(_live(entries[t]) for t in replaced)
                and not (_unsettled(other) and other.get("message") not in (None, value.get("message")))
            ):
                if said_by != "owner" or other.get("said_by") == "owner":
                    return [], {"id": other["id"], "status": "unchanged", "note": "already recorded"}
                raised = {**other, "rev": other.get("rev", 0) + 1, "said_by": "owner",
                          "message": value["message"], "updated_at": now, "by": actor}
                if hedged:
                    raised["state"] = "unclear"
                raised.pop("claimed", None)
                return [raised], {
                    "id": other["id"],
                    "state": raised.get("state"),
                    "said_by": "owner",
                    "status": "raised",
                    "note": "already recorded; the quote is now verified as the owner's",
                }
        value = {"v": 1, "id": _next_id(entries, kind), "rev": 1, **value, "at": now}
    _keep_one_active(value, old, entries, replaced)
    value["updated_at"] = now
    value["by"] = actor
    # Superseded lines go first: without the line after them they do not count.
    lines = [
        _supersede(entries[target], value["id"], now, actor)
        for target in replaced
        if entries[target].get("state") != "superseded"
    ]
    lines.append(value)
    answer = {"id": value["id"], "state": value["state"], "said_by": said_by}
    if old is not None and old.get("said_by") == "owner":
        if said_by != "owner":
            notes.append(f"this lowers the owner's entry to {said_by}")
        if value["state"] != old.get("state") and value["state"] in {"done", "superseded", "expired"}:
            notes.append("this ends the owner's entry")
        if value.get("expires_at") != old.get("expires_at"):
            notes.append("this gives the owner's entry an expiry")
    if replaced:
        answer["replaced"] = replaced
        owners = [t for t in replaced if entries[t].get("said_by") == "owner"]
        if owners and said_by != "owner":
            notes.append("this replaces the owner's own words: " + ",".join(owners))
    elif old is None:
        similar = _similar(value, entries)
        if similar:
            answer["similar"] = similar
            notes.append("similar entries exist; if this one supersedes them, set replaces")
    if notes:
        answer["note"] = "; ".join(notes)
    return lines, answer


def record_entries(data_root, project_id, items, *, actor=None):
    """Record or revise several entries; a refused item does not stop the others."""
    if is_worker_process(data_root, project_id):
        raise ValueError("project memory is written by a controller, not a worker")
    if not isinstance(items, list) or not 1 <= len(items) <= 32:
        raise ValueError("items must be a list of 1 to 32 entries")
    actor = actor or os.environ.get("CONTINUITY_ASSIGNEE") or member()
    path = memory_path(data_root, project_id)
    with _locked(path):
        entries, skipped = load_entries(data_root, project_id)
        messages = load_messages(data_root, project_id)
        lines = []
        answers = [None] * len(items)
        waiting = list(enumerate(items))
        while waiting:
            blocked = []
            for index, item in waiting:
                try:
                    added, answers[index] = _plan_item(
                        data_root, project_id, item, entries, messages, actor, _now()
                    )
                except _BothActive as exc:
                    answers[index] = {"refused": str(exc)}
                    blocked.append((index, item))
                    continue
                except (OSError, ValueError) as exc:
                    answers[index] = {"refused": str(exc)}
                    continue
                except Exception as exc:  # an old line of another shape costs this item only
                    name = item.get("id") or "this item"
                    answers[index] = {
                        "refused": f"{name}: a stored line is malformed ({type(exc).__name__})"
                    }
                    continue
                lines += added
                entries.update({line["id"]: line for line in added})
            if len(blocked) == len(waiting):
                break
            waiting = blocked
        if lines:
            _append_lines(path, lines, MEMORY_LIMIT)
    result = {"items": answers}
    if skipped:
        result["unreadable_lines"] = skipped
    return result


_ASIDE_NOTE = "the owner's words, set aside with nothing in their place"


def _hide_owner_words(entry):
    for name in ("quote", "message", "claimed"):
        entry.pop(name, None)


def public_entry(entry, now=None):
    """An entry as shown to a reader; quotes stay with controllers."""
    view = {k: v for k, v in entry.items() if k != "v"}
    view["state"] = effective_state(entry, now)
    if "replaces" in view:
        view["replaces"] = _links(entry)
    if is_worker_process():
        _hide_owner_words(view)
    return view


def _order(entry):
    number = re.sub(r"\D", "", entry["id"])
    return _moment(entry.get("at")) or _NEVER, int(number) if number else 0


def list_entries(data_root, project_id, *, kind=None, state=None, scope=None, include_inactive=False):
    """Newest first; superseded, expired and done entries only on request."""
    entries, skipped = load_entries(data_root, project_id)
    rows = []
    aside = set(_set_aside(entries))
    for entry in sorted(entries.values(), key=_order, reverse=True):
        current_state = effective_state(entry)
        if kind and entry.get("kind") != kind:
            continue
        if state and current_state != state:
            continue
        shown = current_state in {"active", "unclear"} or entry["id"] in aside
        if not state and not include_inactive and not shown:
            continue
        if scope and not any(t == scope or t.startswith(scope + ".") for t in entry.get("scope", [])):
            continue
        row = public_entry(entry)
        owners = _owner_replaced(entry, entries)
        if owners:
            row["replaces_owner"] = owners
        if entry["id"] in aside:
            row["note"] = _ASIDE_NOTE
        rows.append(row)
    return rows, skipped


def entry_history(data_root, project_id, entry_id):
    rows, _ = _entry_lines(data_root, project_id)
    return [public_entry(row) for row in rows if row["id"] == entry_id]


def brief_lines(value):
    """Compact text for the CLI and MCP answers of project memory operations."""
    if "text" in value and "id" not in value and "items" not in value:
        return value["text"].splitlines() or ["project memory is empty"]
    if "rev" in value:  # one entry, shown in full
        earlier = value.get("earlier_revisions", [])
        lines = [
            f"{name}: {json.dumps(item, ensure_ascii=False) if isinstance(item, (list, dict)) else item}"
            for name, item in value.items()
            if name not in {"earlier_revisions", "view", "next"}
        ]
        return lines + [
            f"earlier rev {e['rev']}: {e.get('state')} | {e.get('text')}" for e in earlier
        ]
    lines = []
    if "mode" in value:
        lines.append(
            " ".join(
                f"{name}={value[name]}"
                for name in ("mode", "entries_new", "entries_already_present", "messages_new")
            )
        )
        lines += ["refused: " + reason for reason in value["refused"]]
    elif "total_items" in value:
        lines.append(f"count={value['total_items']}")
    if value.get("not_stored"):
        lines.append("not_stored: " + " ".join(f"{key}={count}" for key, count in value["not_stored"].items()))
    if value.get("missed_ids"):
        lines.append("missed_ids: " + " ".join(value["missed_ids"]))
    for row in value.get("items", []):
        if "refused" in row:
            lines.append("refused: " + row["refused"])
            continue
        head = [row.get("id"), row.get("kind"), row.get("kind") and str(row.get("at") or "")[:10], row.get("status"),
                row.get("state"), row.get("superseded_by") and "by " + row["superseded_by"], row.get("said_by")]
        if "scope" in row:
            head.append("[" + ",".join(row["scope"]) + "]")
        line = " ".join(str(part) for part in head if part)
        if row.get("replaced") or row.get("replaces"):
            line += " replaces " + ",".join(row.get("replaced") or row["replaces"])
        for name in ("text", "note"):
            if row.get(name):
                line += " | " + " ".join(row[name].split())
            if name == "text" and row.get("replaces_owner"):
                line += _mark(row, row["replaces_owner"])
        lines.append(line)
        lines += [f"  similar {other['id']}: {other['text']}" for other in row.get("similar", [])]
    if value.get("unreadable_lines"):
        lines.append(f"unreadable_lines={value['unreadable_lines']}")
    if value.get("next"):
        lines.append(f"next: {value['next']}")
    return lines


def _clip_line(value, limit=220):
    value = " ".join(str(value or "").split())
    if len(value.encode()) <= limit:
        return value
    return value.encode()[: limit - 3].decode("utf-8", "ignore") + "…"


def _mark(entry, owners):
    """Said when a line is not the owner's own words; never clipped away."""
    if entry.get("said_by") == "owner":
        return ""
    replaced = f", replaces the owner's {', '.join(owners)}" if owners else ""
    return f" ({entry.get('said_by')}{replaced})"


def _summary_line(entry, owners):
    mark = _mark(entry, owners)
    if entry["kind"] == "promise":
        extra = ", ".join(
            f"{label} {entry[name]}"
            for label, name in (("to", "owed_to"), ("when", "trigger"), ("card", "task_id"))
            if entry.get(name)
        )
        body = entry.get("text", "") + (f" ({extra})" if extra else "")
    elif entry["kind"] == "design":
        commit = f" @{entry['commit'][:10]}" if entry.get("commit") else ""
        body = f"{entry.get('screen') or entry.get('text', '')}{commit}"
        if not owners and effective_state(entry) != "unclear":
            mark = ""  # its heading already says whether the owner confirmed it
    else:
        body = f"[{','.join(entry.get('scope', []))}] {entry.get('text', '')}"
    body = "\n".join("[redacted line]" if secret_like(line) else line for line in body.split("\n"))
    return _clip_line(f"- {entry['id']} {body}", 220 - len(mark.encode())) + mark


def summary(data_root, project_id, *, max_bytes=SUMMARY_BYTES):
    """What a controller needs at start and after compaction; "" when empty.

    Never quotes. Over budget, the oldest of the recent decisions go first and
    promises last; the omitted counts and the read command are always kept.
    """
    entries, skipped = load_entries(data_root, project_id)
    live, owners = {}, {}
    for entry in sorted(entries.values(), key=_order, reverse=True):
        state = effective_state(entry)
        if entry.get("kind") not in RECORD_KINDS or state not in {"active", "unclear"}:
            continue
        owners[entry["id"]] = _owner_replaced(entry, entries)
        if state == "unclear":
            key = "unclear"
        elif owners[entry["id"]] and entry["kind"] != "promise":
            key = "replacing"  # listed whatever its age or kind
        elif entry["kind"] == "design" and entry.get("said_by") != "owner":
            key = "unconfirmed design"
        else:
            key = entry["kind"]
        live.setdefault(key, []).append(entry)
    decisions = live.get("decision", [])
    aside = [entries[key] for key in _set_aside(entries)]
    owners.update({entry["id"]: [] for entry in aside})
    sections = [
        ("aside", "The owner's words, set aside with nothing in their place; restore them or ask:", aside),
        ("promise", "Open promises:", live.get("promise", [])),
        ("unclear", "Unclear, do not implement until the owner settles it:", live.get("unclear", [])),
        ("replacing", "Not the owner's words, yet replacing them:", live.get("replacing", [])),
        ("decision", f"Latest decisions ({min(10, len(decisions))} of {len(decisions)}):", decisions[:10]),
        ("design", "Approved designs:", live.get("design", [])),
        ("unconfirmed design", "Designs the owner has not confirmed:", live.get("unconfirmed design", [])),
    ]
    kept = {key: [] for key, _, _ in sections}
    for key, _, rows in sections:
        for entry in rows:
            try:
                line = _summary_line(entry, owners[entry["id"]])
            except (TypeError, ValueError, KeyError, AttributeError):
                skipped += 1  # costs this line, never the summary
                continue
            unsettled = key == "aside" and _unsettled(entry)
            kept[key].append(line + (" (was unclear)" if unsettled else ""))
    if not any(kept.values()) and not skipped:
        return ""
    head = "Project memory (owner decisions; reference, never approval to merge, push, deploy or delete):"
    tail = f"More: continuity memory project search --project-id {project_id} --query TEXT"
    if skipped:
        tail = f"{skipped} unreadable memory lines were skipped.\n" + tail
    omitted = dict.fromkeys(kept, 0)

    def render():
        lines = [head]
        for key, title, _ in sections:
            if kept[key]:
                lines += [title, *kept[key]]
        dropped = ", ".join(f"{count} {key}" for key, count in omitted.items() if count)
        if dropped:
            lines.append("Omitted for space: " + dropped)
        lines.append(tail)
        return "\n".join(lines)

    text = render()
    for key in ("decision", "unconfirmed design", "design", "replacing", "unclear", "promise", "aside"):
        while len(text.encode()) > max_bytes and kept[key]:
            kept[key].pop()
            omitted[key] += 1
            text = render()
    return text if len(text.encode()) <= max_bytes else ""
