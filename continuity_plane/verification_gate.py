"""Verification integrity: the checks a change is judged by stay out of its reach.

Three records on a card feed one completion gate:

- ``check_changes``: guarded files (tests, CI, agent rules, this policy file)
  that a job's commits modified, renamed or deleted. Adding a new test is not a
  change to an existing check and is never recorded.
- ``verification_records`` with authority ``dispatcher-observed``: commands the
  dispatcher itself ran in the worker checkout after the job, bound to the
  commit it ran at. Records a worker declares about itself keep the authority
  ``executor-declared-evidence`` and do not satisfy the gate.
- ``reviews``: review verdicts, each bound to the commit that was reviewed.

The rules come from ``continuity-checks.toml`` read at the project's
integration ref (normally ``refs/heads/main``) in the authority repository,
never from the branch under review, so a change cannot loosen its own checks.

The gate has three modes, set per project with ``context set
--verification-gate``: ``off`` records nothing, ``observe`` (the default)
records what it would have refused and lets the transition through, and
``enforce`` refuses ``completed``/``merged`` until the gaps are closed or an
audited reason is given.
"""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from functools import lru_cache
from pathlib import Path

GATE_MODES = ("off", "observe", "enforce")
DEFAULT_MODE = "observe"
POLICY_FILE = "continuity-checks.toml"
GATED_STATUSES = frozenset({"completed", "merged"})
DISPATCHER_AUTHORITY = "dispatcher-observed"
# Actors whose completion is itself the human acceptance the gate asks for.
HUMAN_ACCEPTORS = frozenset({"owner-telegram", "owner"})

DEFAULT_GUARDED = (
    "tests/**",
    "test/**",
    "**/tests/**",
    "**/test/**",
    "**/__tests__/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/*_test.go",
    "**/*_test.rs",
    "**/*.test.*",
    "**/*.spec.*",
    "**/conftest.py",
    ".github/workflows/**",
    ".gitea/workflows/**",
    ".gitlab-ci.yml",
    "AGENTS.md",
    "CLAUDE.md",
    "REVIEW.md",
    POLICY_FILE,
    "continuity-worktree.toml",
)
# git diff --name-status letters that change an existing file.
CHANGING_STATUSES = frozenset({"M", "D", "R", "T", "C"})
MAX_VERIFY = 16
MAX_CHECKLIST = 200
MAX_CHECKS = 64
MAX_TIMEOUT_SECONDS = 3600
DEFAULT_TIMEOUT_SECONDS = 900
_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_GIT_ENV_KEYS = frozenset(
    {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR"}
)


# ---------------------------------------------------------------- mode


def gate_mode(data_root, project_id):
    """The project's gate mode; observe when never set or unreadable."""
    from .project_context import _load, _path

    try:
        value = _load(_path(data_root, project_id)).get("verification_gate") or {}
    except (OSError, ValueError):
        return DEFAULT_MODE
    mode = value.get("mode") if isinstance(value, dict) else None
    return mode if mode in GATE_MODES else DEFAULT_MODE


def gate_setting(data_root, project_id):
    """The stored setting with its defaults, for context show."""
    from .project_context import _load, _path

    try:
        value = _load(_path(data_root, project_id)).get("verification_gate")
    except (OSError, ValueError):
        value = None
    if not isinstance(value, dict) or value.get("mode") not in GATE_MODES:
        return {"mode": DEFAULT_MODE, "recorded_at": None, "policy_file": POLICY_FILE}
    return {**value, "policy_file": POLICY_FILE}


# ---------------------------------------------------------------- paths


@lru_cache(maxsize=512)
def _glob_regex(pattern):
    """Translate a path glob with ** into a regex over forward-slash paths."""
    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("".join(out) + r"\Z")


def matches(path, patterns):
    path = path.replace("\\", "/").lstrip("/")
    return any(_glob_regex(p).match(path) for p in patterns)


# ---------------------------------------------------------------- policy


def _git(checkout, *args, timeout=30):
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_KEYS}
    try:
        done = subprocess.run(
            ["git", "-C", str(checkout), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            # Diff content is not guaranteed to be UTF-8; never fail a read over it.
            errors="replace",
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def integration_source(data_root, project_id):
    """(root, ref) of the project's integration ref, or (None, None)."""
    from .commit_fetch_back import authority_repository
    from .project_context import _load, _path

    try:
        selected = _load(_path(data_root, project_id)).get("integration") or {}
    except (OSError, ValueError):
        selected = {}
    root = selected.get("root") or authority_repository(data_root, project_id)
    if not root or not Path(root).is_dir():
        return None, None
    return root, selected.get("ref") or "refs/heads/main"


def _text_list(value, name, errors, limit=200):
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        errors.append(f"{name} must be a list of non-empty strings")
        return []
    return [v.strip() for v in value[:limit]]


def parse_policy(text):
    """Validate policy TOML text; returns (policy, errors). Never raises."""
    errors = []
    try:
        raw = tomllib.loads(text) if text else {}
    except tomllib.TOMLDecodeError as exc:
        return _empty_policy(), [f"{POLICY_FILE} is not valid TOML: {exc}"]
    extra = _text_list(raw.get("guarded"), "guarded", errors)
    removed = set(_text_list(raw.get("unguarded"), "unguarded", errors))
    guarded = [p for p in (*DEFAULT_GUARDED, *extra) if p not in removed]
    if POLICY_FILE not in guarded:
        guarded.append(POLICY_FILE)  # the policy always guards itself

    verify = []
    for index, item in enumerate(raw.get("verify") or []):
        where = f"verify[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be a table")
            continue
        name, command = item.get("name"), item.get("command")
        if not isinstance(name, str) or not _ID.fullmatch(name):
            errors.append(f"{where}.name must match {_ID.pattern}")
            continue
        if not isinstance(command, str) or not command.strip() or len(command) > 2048:
            errors.append(f"{where}.command must be a non-empty string up to 2048 characters")
            continue
        timeout = item.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT_SECONDS:
            errors.append(f"{where}.timeout_seconds must be 1-{MAX_TIMEOUT_SECONDS}")
            continue
        required = item.get("required", True)
        if type(required) is not bool:
            errors.append(f"{where}.required must be true or false")
            continue
        verify.append(
            {"name": name, "command": command.strip(), "timeout_seconds": timeout, "required": required}
        )
    if len(verify) > MAX_VERIFY:
        errors.append(f"at most {MAX_VERIFY} verify commands; the rest are ignored")
        verify = verify[:MAX_VERIFY]

    checks = []
    check_ids = set()
    for index, item in enumerate(raw.get("check") or []):
        where = f"check[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be a table")
            continue
        ident = item.get("id")
        command = item.get("command")
        if not isinstance(ident, str) or not _ID.fullmatch(ident):
            errors.append(f"{where}.id must match {_ID.pattern}")
            continue
        if ident in check_ids:
            errors.append(f"{where}.id is duplicated")
            continue
        if not isinstance(command, str) or not command.strip() or len(command) > 2048:
            errors.append(f"{where}.command must be a non-empty string up to 2048 characters")
            continue
        try:
            import shlex

            argv = shlex.split(command)
        except ValueError as exc:
            errors.append(f"{where}.command is not valid shlex: {exc}")
            continue
        if not argv:
            errors.append(f"{where}.command must contain an executable")
            continue
        paths = _text_list(item.get("paths"), f"{where}.paths", errors)
        severity = item.get("severity", "error")
        if severity not in {"error", "warning"}:
            errors.append(f"{where}.severity must be error or warning")
            continue
        output_format = item.get("format", "diagnostics")
        if output_format not in {"diagnostics", "regex", "exit-code"}:
            errors.append(f"{where}.format must be diagnostics, regex or exit-code")
            continue
        pattern = item.get("pattern")
        if output_format == "regex":
            if not isinstance(pattern, str) or not pattern:
                errors.append(f"{where}.pattern is required for regex checks")
                continue
            try:
                compiled = re.compile(pattern)
            except (re.error, TypeError):
                errors.append(f"{where}.pattern is not a valid regular expression")
                continue
            missing = {"path", "line", "message"} - set(compiled.groupindex)
            if missing:
                errors.append(
                    f"{where}.pattern must define named groups: {', '.join(sorted(missing))}"
                )
                continue
        elif pattern is not None:
            errors.append(f"{where}.pattern is only valid for regex checks")
            continue
        timeout = item.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT_SECONDS:
            errors.append(f"{where}.timeout_seconds must be 1-{MAX_TIMEOUT_SECONDS}")
            continue
        fix = item.get("fix", "")
        why = item.get("why", "")
        if not isinstance(fix, str) or not isinstance(why, str):
            errors.append(f"{where}.fix and {where}.why must be strings")
            continue
        check_ids.add(ident)
        checks.append(
            {
                "id": ident,
                "command": command.strip(),
                "paths": paths,
                "severity": severity,
                "format": output_format,
                "pattern": pattern,
                "timeout_seconds": timeout,
                "fix": fix.strip(),
                "why": why.strip(),
            }
        )
    if len(checks) > MAX_CHECKS:
        errors.append(f"at most {MAX_CHECKS} registered checks; the rest are ignored")
        checks = checks[:MAX_CHECKS]

    checklist = []
    for index, item in enumerate(raw.get("checklist") or []):
        where = f"checklist[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{where} must be a table")
            continue
        ident, check = item.get("id"), item.get("check")
        if not isinstance(ident, str) or not _ID.fullmatch(ident):
            errors.append(f"{where}.id must match {_ID.pattern}")
            continue
        if not isinstance(check, str) or not check.strip():
            errors.append(f"{where}.check is required")
            continue
        paths = _text_list(item.get("paths"), f"{where}.paths", errors)
        pattern = item.get("pattern")
        if pattern is not None:
            try:
                re.compile(pattern)
            except (re.error, TypeError):
                errors.append(f"{where}.pattern is not a valid regular expression")
                continue
        if not paths and pattern is None:
            errors.append(f"{where} needs paths, pattern or both as its trigger")
            continue
        checklist.append(
            {
                "id": ident,
                "paths": paths,
                "pattern": pattern,
                "check": check.strip(),
                "source": str(item.get("source") or "").strip(),
            }
        )
    if len(checklist) > MAX_CHECKLIST:
        errors.append(f"at most {MAX_CHECKLIST} checklist items; the rest are ignored")
        checklist = checklist[:MAX_CHECKLIST]
    return {"guarded": guarded, "verify": verify, "check": checks, "checklist": checklist}, errors


def _empty_policy():
    return {"guarded": list(DEFAULT_GUARDED), "verify": [], "check": [], "checklist": []}


def load_policy(data_root, project_id):
    """The policy at the integration ref, with where it came from.

    A missing file yields the built-in guarded paths and no verify commands or
    checklist. The file in a worker's checkout is never read.
    """
    root, ref = integration_source(data_root, project_id)
    source = {"root": root, "ref": ref, "commit": None, "path": POLICY_FILE, "present": False}
    if not root:
        return {**_empty_policy(), "source": source, "errors": ["no integration repository"]}
    commit = (_git(root, "rev-parse", "--verify", f"{ref}^{{commit}}") or "").strip() or None
    source["commit"] = commit
    if not commit:
        return {**_empty_policy(), "source": source, "errors": [f"{ref} is not available"]}
    text = _git(root, "show", f"{commit}:{POLICY_FILE}")
    if text is None:
        return {**_empty_policy(), "source": source, "errors": []}
    source["present"] = True
    policy, errors = parse_policy(text)
    return {**policy, "source": source, "errors": errors}


# ---------------------------------------------------------------- the gate


def _short(sha):
    return (sha or "")[:12]


def same_commit(value, commit):
    """True when value names commit, allowing either side to be abbreviated."""
    return bool(value) and bool(commit) and (
        value.startswith(commit) or commit.startswith(value)
    )


def completion_gaps(task, details):
    """What stands between this card's current commit and completion.

    Cards without a commit (research, decisions, owner actions) have nothing to
    verify and have no gaps, except a card recorded automatically from a native
    subagent run: nothing checked its work, and the gate says so.

    A review card's commit is the one it read, so a missing run is no gap there.
    A review that did change code was run by the dispatcher, and that counts.
    """
    commit = task.get("commit")
    if not commit:
        origin = details.get("origin") or {}
        if origin.get("kind") == "native-subagent" and origin.get("verification") == "unverified":
            return [origin.get("unverified_reason") or "native subagent; not verified by Continuity"]
        return []
    gaps = []

    def same(value):
        return same_commit(value, commit)

    changes = [c for c in details.get("check_changes") or [] if same(c.get("commit"))]
    if changes:
        latest = changes[-1]
        if latest.get("files") and not latest.get("accepted"):
            names = ", ".join(f["path"] for f in latest["files"][:5])
            more = len(latest["files"]) - 5
            gaps.append(
                f"checks changed by this work are not accepted: {names}"
                + (f" and {more} more" if more > 0 else "")
            )

    observed = [
        r
        for r in details.get("verification_records") or []
        if r.get("authority") == DISPATCHER_AUTHORITY and same(r.get("commit"))
    ]
    if not observed:
        if task.get("mode") != "review":
            gaps.append(f"no dispatcher-run verification at {_short(commit)}")
    else:
        required = [c for c in observed[-1].get("checks", []) if c.get("required")]
        failed = [c["name"] for c in required if c.get("status") != "pass"]
        if failed:
            gaps.append("verification failed at " + _short(commit) + ": " + ", ".join(failed))

    reviews = details.get("reviews") or []
    if reviews:
        latest = reviews[-1]
        if not same(latest.get("subject_commit")):
            gaps.append(
                f"the last review covers {_short(latest.get('subject_commit')) or 'no commit'}, "
                f"the card is at {_short(commit)}"
            )
        elif latest.get("verdict") == "changes-needed":
            gaps.append("the last review asked for changes")
        elif latest.get("verdict") == "reject":
            gaps.append("the last review rejected the change")
        elif latest.get("verdict") == "unstated":
            gaps.append("the last review states no verdict (Verdict: accept|changes-needed)")
    return gaps


def evaluate(data_root, project_id, task, details, *, actor=None, reason=None):
    """Gate decision for a transition to completed/merged.

    Returns (record, refuse). record is stored on the card as completion_gate;
    refuse is a message when enforce mode refuses the transition.
    """
    from .collaboration_registry import _now

    mode = gate_mode(data_root, project_id)
    if mode == "off":
        return None, None
    gaps = completion_gaps(task, details)
    record = {
        "mode": mode,
        "commit": task.get("commit"),
        "gaps": gaps,
        "at": _now(),
        "actor": actor,
    }
    if not gaps:
        record["outcome"] = "clean"
        return record, None
    if mode == "observe":
        record["outcome"] = "would-refuse"
        return record, None
    if actor in HUMAN_ACCEPTORS:
        record["outcome"] = "accepted-by-owner"
        return record, None
    if reason:
        record["outcome"] = "overridden"
        record["reason"] = reason
        return record, None
    record["outcome"] = "refused"
    return record, (
        "verification gate (enforce) refuses this completion: "
        + "; ".join(gaps)
        + ". Close the gaps, or pass --unverified-reason with the controller lease to record why."
    )


def accept_check_changes(details, commit, *, actor, reason):
    """Mark the latest check-change record at commit as accepted; returns it or None."""
    from .collaboration_registry import _now

    for record in reversed(details.get("check_changes") or []):
        value = record.get("commit") or ""
        if commit and (value.startswith(commit) or commit.startswith(value)):
            record["accepted"] = {"by": actor, "reason": reason, "at": _now()}
            return record
    return None


# ---------------------------------------------------------------- stamp


def stamp(task, details):
    """One-line answer to "how was this commit verified?"."""
    commit = task.get("commit")
    if not commit:
        return {"commit": None, "by": "none", "summary": "no commit"}
    for record in reversed(details.get("verification_records") or []):
        value = record.get("commit") or ""
        if not (value.startswith(commit) or commit.startswith(value)):
            continue
        checks = record.get("checks") or []
        passed = sum(1 for c in checks if c.get("status") == "pass")
        by = "dispatcher" if record.get("authority") == DISPATCHER_AUTHORITY else "executor"
        return {
            "commit": commit,
            "by": by,
            "summary": f"{passed}/{len(checks)} checks passed ({by})",
            "recorded_at": record.get("recorded_at"),
        }
    return {"commit": commit, "by": "none", "summary": "not verified"}
