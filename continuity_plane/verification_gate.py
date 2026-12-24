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
import hashlib
import json
import re
import subprocess
import tomllib
from datetime import datetime, timezone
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
        return {
            "mode": DEFAULT_MODE,
            "recorded_at": None,
            "policy_file": POLICY_FILE,
            "review_submission_gate": review_submission_gate_mode(data_root, project_id),
        }
    return {
        **value,
        "policy_file": POLICY_FILE,
        "review_submission_gate": review_submission_gate_mode(data_root, project_id),
    }


REVIEW_SUBMISSION_MODES = ("off", "observe", "enforce")
DEFAULT_REVIEW_SUBMISSION_MODE = "off"
EVIDENCE_BUNDLE_SCHEMA = "context.egat-evidence-bundle/v1alpha1"


def review_submission_gate_mode(data_root, project_id):
    """Return the explicit-submit policy without changing card state.

    This is deliberately separate from ``verification_gate``.  The first
    rollout is observe-only; an ``enforce`` value is recorded as a policy
    observation until the submit lifecycle card adds the transition guard.
    """
    from .project_context import _load, _path

    try:
        context = _load(_path(data_root, project_id))
    except (OSError, ValueError):
        context = {}
    value = context.get("review_submission_gate")
    if isinstance(value, dict):
        value = value.get("mode")
    if value not in REVIEW_SUBMISSION_MODES:
        nested = context.get("verification_gate")
        value = nested.get("review_submission_gate") if isinstance(nested, dict) else None
        if isinstance(value, dict):
            value = value.get("mode")
    return value if value in REVIEW_SUBMISSION_MODES else DEFAULT_REVIEW_SUBMISSION_MODE


def review_submission_gate_setting(data_root, project_id):
    return {"mode": review_submission_gate_mode(data_root, project_id), "default": DEFAULT_REVIEW_SUBMISSION_MODE}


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


def _canonical_digest(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _full_commit(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) else None


def _policy_digest(
    data_root,
    project_id,
    *,
    integration_ref=None,
    integration_commit=None,
    resolve_ref=True,
):
    policy = _policy_at_commit(
        data_root,
        project_id,
        integration_ref=integration_ref,
        integration_commit=integration_commit,
        resolve_ref=resolve_ref,
    )
    source = policy.get("source") or {}
    return _canonical_digest(
        {
            "source": {
                key: source.get(key)
                for key in ("ref", "commit", "path", "present")
            },
            "errors": policy.get("errors", []),
            "verify": policy.get("verify", []),
            "check": policy.get("check", []),
        }
    )


def _policy_at_commit(
    data_root,
    project_id,
    *,
    integration_ref=None,
    integration_commit=None,
    resolve_ref=True,
):
    """Load the integration policy at a captured commit for replay safety."""
    repo, configured_ref = integration_source(data_root, project_id)
    ref = integration_ref or configured_ref
    commit = _full_commit(integration_commit)
    if commit is None and resolve_ref and repo and ref:
        commit = _full_commit((_git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}") or "").strip())
    source = {"root": repo, "ref": ref, "commit": commit, "path": POLICY_FILE, "present": False}
    if not repo or not commit:
        return {**_empty_policy(), "source": source, "errors": ["integration policy commit unavailable"]}
    text = _git(repo, "show", f"{commit}:{POLICY_FILE}")
    if text is None:
        return {**_empty_policy(), "source": source, "errors": []}
    source["present"] = True
    policy, errors = parse_policy(text)
    return {**policy, "source": source, "errors": errors}


def _policy_check_contract(policy):
    """Return required IDs and the trusted policy definition digest."""
    verify = policy.get("verify") or []
    checks = policy.get("check") or []
    required_ids = [row["name"] for row in verify if row.get("required")]
    required_ids.extend(
        f"check:{row['id']}" for row in checks if row.get("severity", "error") == "error"
    )
    definitions = {"verify": verify, "check": checks}
    return list(dict.fromkeys(required_ids)), _canonical_digest(definitions)


def attach_integrity_scan_refs(details, scan_result):
    """Attach read-only integrity scan finding refs without changing card status."""
    if not isinstance(details, dict) or not isinstance(scan_result, dict):
        return []
    findings = [
        item
        for item in scan_result.get("findings", [])
        if isinstance(item, dict) and isinstance(item.get("evidence_ref"), str)
    ]
    details["integrity_findings"] = findings
    details["integrity_scan"] = {
        "status": scan_result.get("status"),
        "scanner_version": scan_result.get("scanner_version"),
        "mode": scan_result.get("mode"),
        "base": scan_result.get("base"),
        "commit": scan_result.get("commit"),
        "warn_high_count": scan_result.get("warn_high_count", 0),
        "warn_low_count": scan_result.get("warn_low_count", 0),
        "truncated": bool(scan_result.get("truncated")),
        "unsupported_files": list(scan_result.get("unsupported_files") or []),
        "indeterminate_reasons": list(scan_result.get("indeterminate_reasons") or []),
        "findings": findings,
    }
    return list(dict.fromkeys(item["evidence_ref"] for item in findings))


def evidence_bundle(data_root, project_id, task, details, *, attempt_id=None):
    """Build the bounded, commit-bound evidence contract for a submission."""
    commit = _full_commit(task.get("commit")) or (
        task.get("commit") if isinstance(task.get("commit"), str) else ""
    )
    policy = load_policy(data_root, project_id)
    policy_source = policy.get("source") or {}
    integration_ref = policy_source.get("ref")
    integration_commit = _full_commit(policy_source.get("commit"))
    if not integration_commit:
        raise ValueError("evidence bundle is not evaluable: integration policy commit unavailable")
    records = [
        row
        for row in details.get("verification_records", [])
        if isinstance(row, dict)
        and row.get("authority") == DISPATCHER_AUTHORITY
        and same_commit(row.get("commit"), task.get("commit"))
    ]
    required_check_ids, definition_digest = _policy_check_contract(policy)
    evidence_refs = list(dict.fromkeys(
        f"dispatcher-verification://{task.get('task_id')}"
        f"/{row.get('job_id') or 'unknown'}/{row.get('commit')}"
        for row in records
    ))
    review = (details.get("reviews") or [{}])[-1]
    review_ref = None
    if review.get("review_task_id") and review.get("subject_commit"):
        review_ref = f"review-binding://{review['review_task_id']}/{review['subject_commit']}"
    scan_findings = (
        (details.get("integrity_scan") or {}).get("findings", [])
        if isinstance(details.get("integrity_scan"), dict)
        else []
    )
    findings_refs = [
        item.get("evidence_ref")
        for item in [*details.get("integrity_findings", []), *scan_findings]
        if isinstance(item, dict) and isinstance(item.get("evidence_ref"), str)
    ]
    binding = details.get("execution_binding") or {}
    selected_attempt = attempt_id or binding.get("attempt_id")
    return {
        "schema_version": EVIDENCE_BUNDLE_SCHEMA,
        "task_id": task.get("task_id"),
        "attempt_id": selected_attempt,
        "commit": commit,
        "integration_ref": integration_ref,
        "integration_commit": integration_commit,
        "required_check_ids": required_check_ids,
        "check_definition_sha256": definition_digest,
        "dispatcher_evidence_refs": evidence_refs,
        "finding_refs": list(dict.fromkeys(findings_refs)),
        "review_binding_ref": review_ref,
    }


def review_submission_gaps(task, details, data_root=None, project_id=None):
    """Return reasons an explicit review submission would be held."""
    commit = _full_commit(task.get("commit"))
    if not commit:
        return ["submission does not name a full 40-character commit"]
    observed = [
        row
        for row in details.get("verification_records", [])
        if isinstance(row, dict)
        and row.get("authority") == DISPATCHER_AUTHORITY
        and row.get("commit") == commit
    ]
    if not observed:
        stale = any(
            isinstance(row, dict)
            and row.get("authority") == DISPATCHER_AUTHORITY
            and row.get("commit")
            for row in details.get("verification_records", [])
        )
        return [
            "dispatcher evidence is stale for the submitted commit"
            if stale
            else "no dispatcher-observed evidence at the submitted commit"
        ]
    latest = observed[-1]
    checks = [row for row in latest.get("checks", []) if isinstance(row, dict)]
    if data_root is None or project_id is None:
        return ["trusted integration policy was not supplied to the evidence gate"]
    policy = load_policy(data_root, project_id)
    policy_source = policy.get("source") or {}
    required_ids, digest = _policy_check_contract(policy)
    if not policy_source.get("commit") or not policy_source.get("ref"):
        return ["trusted integration policy ref or commit is unavailable"]
    observed_policy = latest.get("policy") or {}
    if observed_policy.get("ref") != policy_source.get("ref"):
        return ["dispatcher evidence integration ref does not match current policy"]
    if observed_policy.get("commit") != policy_source.get("commit"):
        return ["dispatcher evidence integration commit does not match current policy"]
    if observed_policy.get("check_definition_sha256") != digest:
        return ["dispatcher evidence check definition digest does not match current policy"]
    if observed_policy.get("required_check_ids") != required_ids:
        return ["dispatcher evidence required check ids do not match current policy"]
    if not required_ids:
        return ["no-required-checks"]
    by_name = {row.get("name"): row for row in checks}
    required = [by_name.get(check_id) for check_id in required_ids]
    if any(row is None for row in required):
        return ["dispatcher evidence is missing required check definitions"]
    expected_commands = {
        row["name"]: row["command"]
        for row in policy.get("verify", [])
        if row.get("required")
    }
    expected_commands.update(
        {f"check:{row['id']}": row["command"] for row in policy.get("check", [])
         if row.get("severity", "error") == "error"}
    )
    if any(
        row.get("required") is not True
        or row.get("command") != expected_commands.get(check_id)
        for check_id, row in zip(required_ids, required)
    ):
        return ["dispatcher evidence commands do not match trusted required checks"]
    if not required:
        return ["dispatcher evidence has no required checks"]
    failed = [row.get("name", "unknown") for row in required if row.get("status") != "pass"]
    if failed:
        return ["required dispatcher checks did not pass: " + ", ".join(failed)]
    if latest.get("dirty") is not False:
        return ["dispatcher evidence checkout cleanliness is unknown or dirty"]
    return []


def record_review_submission(
    data_root,
    project_id,
    task,
    details,
    *,
    actor=None,
    attempt_id=None,
    review_task_id=None,
):
    """Record an idempotent submission and observe-only evidence evaluation."""
    from .collaboration_registry import _record_change, _now

    bundle_error = None
    try:
        bundle = evidence_bundle(data_root, project_id, task, details, attempt_id=attempt_id)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        bundle_error = str(exc)[:300]
        bundle = {
            "schema_version": EVIDENCE_BUNDLE_SCHEMA,
            "task_id": task.get("task_id"),
            "attempt_id": attempt_id,
            "commit": _full_commit(task.get("commit")),
            "integration_ref": None,
            "integration_commit": None,
            "required_check_ids": [],
            "check_definition_sha256": None,
            "dispatcher_evidence_refs": [],
            "finding_refs": [],
            "review_binding_ref": None,
        }
    commit = bundle["commit"]
    if review_task_id and commit:
        bundle["review_binding_ref"] = f"review-binding://{review_task_id}/{commit}"
    submission_id = f"submission:{task.get('task_id')}:{commit or 'none'}:{bundle.get('attempt_id') or 'unknown'}"
    submission = _record_change(
        data_root,
        project_id,
        "worker.review-submitted",
        task.get("task_id"),
        event_id=submission_id,
        submission_id=submission_id,
        attempt_id=bundle.get("attempt_id"),
        commit=commit,
        integration_ref=bundle.get("integration_ref"),
        integration_commit=bundle.get("integration_commit"),
        required_check_ids=bundle["required_check_ids"],
        check_definition_sha256=bundle["check_definition_sha256"],
        dispatcher_evidence_refs=bundle["dispatcher_evidence_refs"],
        finding_refs=bundle["finding_refs"],
        review_binding_ref=(
            f"review-binding://{review_task_id}/{commit}"
            if review_task_id and commit
            else bundle.get("review_binding_ref")
        ),
        submitted_by=actor,
        submitted_at=_now(),
        state="requested",
        result="pending",
        held_reason=bundle_error,
    )
    mode = review_submission_gate_mode(data_root, project_id)
    gaps = (["evidence bundle could not be written: " + bundle_error] if bundle_error else
            review_submission_gaps(task, details, data_root, project_id))
    if mode in {"observe", "enforce"}:
        _record_change(
            data_root,
            project_id,
            "worker.evidence-gate-evaluated",
            task.get("task_id"),
            event_id=f"{submission_id}:gate",
            submission_id=submission_id,
            mode=mode,
            would_hold=bool(gaps),
            reason="; ".join(gaps),
            reasons=gaps,
            state="held" if mode == "enforce" and gaps else "eligible" if mode == "enforce" else "would-hold" if gaps else "would-pass",
            result="held" if gaps else "eligible",
            held_reason="; ".join(gaps),
            commit=commit,
            evidence_refs=bundle["dispatcher_evidence_refs"],
        )
    return {
        "submission": submission,
        "bundle": bundle,
        "mode": mode,
        "would_hold": bool(gaps),
        "reason": gaps,
        "bundle_error": bundle_error,
    }


def _hold_submission(data_root, project_id, task_id, submission, mode, reason):
    from .collaboration_registry import (
        _atomic_write, _ledger_path, _load_ledger, _locked, _now, _record_change,
    )

    if not isinstance(submission, dict):
        submission = {"attempt_id": None, "commit": None, "evidence_refs": []}
    submission.update(
        state="would-hold" if mode == "observe" else "held",
        result="held",
        held_reason=reason,
        next_action="Resolve the submission evidence failure before review.",
    )
    event_id = (
        f"submission:{task_id}:{submission.get('commit') or 'none'}:"
        f"{submission.get('attempt_id') or 'unknown'}:gate:final"
    )
    _record_change(
        data_root, project_id, "worker.evidence-gate-evaluated", task_id,
        event_id=event_id, submission_id=event_id.rsplit(":gate:final", 1)[0],
        mode=mode, state=submission["state"], would_hold=True, result="held",
        reason=reason, reasons=[reason], commit=submission.get("commit"),
        evidence_refs=submission.get("evidence_refs", []),
    )
    path = _ledger_path(data_root, project_id)
    with _locked(path):
        ledger = _load_ledger(data_root, project_id)
        ledger.setdefault("task_details", {}).setdefault(task_id, {})["submission"] = submission
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
    return {"state": submission["state"], "reason": reason}


def finalize_review_submission(data_root, project_id, task_id):
    """Evaluate the latest explicit submission after dispatcher post-processing."""
    from .collaboration_registry import _record_change, load_task_record, update_task

    record = load_task_record(data_root, project_id=project_id, task_id=task_id)
    if record is None:
        return {"state": "held", "reason": "task record is unavailable"}
    task, details = record["task"], record["details"]
    submission = details.get("submission")
    mode = review_submission_gate_mode(data_root, project_id)
    if mode == "off":
        return {"state": "off"}
    binding = record.get("execution_binding") or {}
    write_error = binding.get("submission_write_error")
    if write_error:
        return _hold_submission(
            data_root, project_id, task_id, submission, mode,
            "evidence-write-failed",
        )
    if isinstance(submission, dict) and submission.get("attempt_id") != binding.get("attempt_id"):
        return _hold_submission(
            data_root, project_id, task_id, submission, mode,
            "submission-attempt-mismatch",
        )
    if not isinstance(submission, dict):
        reason = "worker did not explicitly submit for review"
        binding = record.get("execution_binding") or {}
        attempt_id = binding.get("attempt_id")
        commit = _full_commit(task.get("commit"))
        policy = load_policy(data_root, project_id)
        required_ids, digest = _policy_check_contract(policy)
        submission = {
            "state": "would-hold" if mode == "observe" else "held",
            "attempt_id": attempt_id,
            "commit": commit,
            "integration_ref": (policy.get("source") or {}).get("ref"),
            "integration_commit": (policy.get("source") or {}).get("commit"),
            "required_check_ids": required_ids,
            "check_definition_sha256": digest,
            "evidence_refs": [],
            "result": "held",
            "held_reason": reason,
            "next_action": "Explicitly submit the completed work for review.",
        }
        from .collaboration_registry import _ledger_path, _locked, _load_ledger, _atomic_write, _now

        path = _ledger_path(data_root, project_id)
        with _locked(path):
            ledger = _load_ledger(data_root, project_id)
            ledger.setdefault("task_details", {}).setdefault(task_id, {})["submission"] = submission
            ledger["updated_at"] = _now()
            _atomic_write(path, ledger)
        _record_change(
            data_root,
            project_id,
            "worker.evidence-gate-evaluated",
            task_id,
            event_id=f"submission:{task_id}:{commit or 'none'}:{attempt_id or 'unknown'}:missing",
            mode=mode,
            state="would-hold" if mode == "observe" else "held",
            would_hold=True,
            result="held",
            reason=reason,
            reasons=[reason],
            commit=commit,
            required_check_ids=required_ids,
            check_definition_sha256=digest,
        )
        return {"state": submission["state"], "reason": reason}
    try:
        required_ids = submission.get("required_check_ids", [])
        gaps = review_submission_gaps(task, details, data_root, project_id)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        gaps = ["evidence evaluation failed: " + str(exc)[:240]]
    try:
        bundle = evidence_bundle(
            data_root,
            project_id,
            task,
            details,
            attempt_id=submission.get("attempt_id"),
        )
        submission["evidence_refs"] = bundle["dispatcher_evidence_refs"]
        policy = load_policy(data_root, project_id)
        source = policy.get("source") or {}
        required_ids, digest = _policy_check_contract(policy)
        if submission.get("integration_commit") != source.get("commit"):
            gaps.append("submission integration commit does not match trusted policy")
        if submission.get("integration_ref") != source.get("ref"):
            gaps.append("submission integration ref does not match trusted policy")
        if submission.get("check_definition_sha256") != digest:
            gaps.append("submission check definition digest does not match trusted policy")
        if submission.get("required_check_ids") != required_ids:
            gaps.append("submission required check ids do not match trusted policy")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        gaps.append("trusted policy evaluation failed: " + str(exc)[:240])
    held = bool(gaps)
    if not required_ids and "no-required-checks" not in gaps:
        gaps.append("no-required-checks")
        held = True
    if submission.get("commit") != task.get("commit"):
        gaps.append("commit-mismatch")
        held = True
    state = "held" if held else "eligible"
    reason = "; ".join(gaps)
    event_id = (
        f"submission:{task_id}:{submission.get('commit') or 'none'}:"
        f"{submission.get('attempt_id') or 'unknown'}:gate:final"
    )
    _record_change(
        data_root,
        project_id,
        "worker.evidence-gate-evaluated",
        task_id,
        event_id=event_id,
        submission_id=event_id.rsplit(":gate:final", 1)[0],
        mode=mode,
        state=("would-hold" if held else "would-pass") if mode == "observe" else state,
        would_hold=held,
        result=state,
        reason=reason,
        reasons=gaps,
        commit=submission.get("commit"),
        integration_commit=submission.get("integration_commit"),
        required_check_ids=submission.get("required_check_ids", []),
        check_definition_sha256=submission.get("check_definition_sha256"),
        evidence_refs=submission.get("evidence_refs", []),
    )
    if held:
        submission.update(state="held" if mode == "enforce" else "would-hold", result="held", held_reason=reason)
        submission["next_action"] = "Resolve required dispatcher evidence before review."
    else:
        submission.update(state="eligible" if mode == "enforce" else "would-pass", result="eligible", held_reason=None)
    from .collaboration_registry import _ledger_path, _locked, _load_ledger, _atomic_write, _now

    path = _ledger_path(data_root, project_id)
    with _locked(path):
        ledger = _load_ledger(data_root, project_id)
        ledger.setdefault("task_details", {}).setdefault(task_id, {})["submission"] = submission
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
    if mode == "enforce" and not held and task.get("status") in {"active", "dispatched"}:
        update_task(
            data_root,
            project_id=project_id,
            task_id=task_id,
            status="ready-for-review",
            actor="dispatcher",
            result=task.get("result"),
        )
    return {"state": state if mode == "enforce" else ("would-hold" if held else "would-pass"), "reason": gaps}


def _replay_events(data_root, project_id, *, as_of=None, events=None):
    if events is None:
        from pathlib import Path

        from .collaboration_registry import _changes_path

        path = _changes_path(Path(data_root), project_id)
        rows = []
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
        except OSError:
            rows = []
    else:
        rows = [dict(row) for row in events if isinstance(row, dict)]
    cutoff = None
    if as_of:
        try:
            cutoff = datetime.fromisoformat(str(as_of).replace("Z", "+00:00"))
            if cutoff.tzinfo is None:
                cutoff = cutoff.replace(tzinfo=timezone.utc)
        except ValueError as exc:
            raise ValueError("as_of must be an ISO-8601 timestamp") from exc
    selected = []
    for row in rows:
        if cutoff is not None:
            try:
                observed = datetime.fromisoformat(
                    str(row.get("observed_at")).replace("Z", "+00:00")
                )
            except ValueError:
                continue
            if observed.tzinfo is None:
                observed = observed.replace(tzinfo=timezone.utc)
            if observed > cutoff:
                continue
        selected.append(row)
    selected.sort(key=lambda row: (int(row.get("cursor", 0)), str(row.get("event_id", ""))))
    prefix = "\n".join(
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for row in selected
    )
    return selected, hashlib.sha256(prefix.encode()).hexdigest()


def replay_evidence_gate(
    data_root,
    project_id,
    *,
    as_of=None,
    events=None,
    code_version=None,
    receipt_path=None,
):
    """Replay explicit submissions against same-commit dispatcher evidence.

    Events that cannot be joined without guessing are returned separately
    instead of being counted as a pass or a failure.  The replay is read-only.
    """
    rows, prefix_digest = _replay_events(data_root, project_id, as_of=as_of, events=events)
    submissions = [row for row in rows if row.get("event") == "worker.review-submitted"]
    evidence = [row for row in rows if row.get("event") == "worker.verification-recorded"]
    results, unjoinable = [], []
    for submission in submissions:
        task_id, commit = submission.get("task_id"), submission.get("commit")
        if not task_id or not _full_commit(commit):
            unjoinable.append(
                {
                    "event": submission.get("event"),
                    "cursor": submission.get("cursor"),
                    "reason": "submission lacks task_id or full commit",
                }
            )
            continue
        matching = [
            row
            for row in evidence
            if row.get("task_id") == task_id and row.get("commit") == commit
        ]
        stale = [
            row
            for row in evidence
            if row.get("task_id") == task_id
            and row.get("commit")
            and row.get("commit") != commit
        ]
        if not matching:
            results.append(
                {
                    "submission_id": submission.get("submission_id"),
                    "task_id": task_id,
                    "commit": commit,
                    "result": "stale" if stale else "missing",
                }
            )
            continue
        latest = matching[-1]
        outcome = (
            "pass"
            if (
                latest.get("outcome") == "pass"
                and not latest.get("required_failed")
                and latest.get("dirty") is not True
            )
            else "fail"
        )
        results.append(
            {
                "submission_id": submission.get("submission_id"),
                "task_id": task_id,
                "commit": commit,
                "result": outcome,
                "evidence_cursor": latest.get("cursor"),
            }
        )
    from .release_version import VERSION

    policy_event = next(
        (
            row
            for row in reversed(submissions)
            if _full_commit(row.get("integration_commit"))
        ),
        None,
    )
    policy_digest = _policy_digest(
        data_root,
        project_id,
        integration_ref=policy_event.get("integration_ref") if policy_event else None,
        integration_commit=policy_event.get("integration_commit") if policy_event else None,
        resolve_ref=policy_event is None and as_of is None,
    )

    receipt = {
        "schema_version": "context.egat-replay-receipt/v1alpha1",
        "project_id": project_id,
        "as_of": as_of,
        "event_prefix_sha256": prefix_digest,
        "code_version": code_version or VERSION,
        "policy_sha256": policy_digest,
        "submissions": results,
        "unjoinable_events": unjoinable,
        "deterministic": True,
    }
    receipt["receipt_sha256"] = _canonical_digest(receipt)
    if receipt_path is not None:
        from pathlib import Path

        target = Path(receipt_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return receipt


replay = replay_evidence_gate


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
