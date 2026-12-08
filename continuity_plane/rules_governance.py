"""Rule metadata, scoped context delivery and diagnostics.

The rule store remains deliberately small.  This module owns the policy that
decides which stored rules are useful to an agent and reports hygiene issues
without making legacy rule documents unreadable.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tomllib
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from .collaboration_registry import (
    _atomic_write,
    _locked,
    _load_ledger,
    default_data_root,
    list_projects,
    project_data_dir,
)


ROLE_BUDGETS = {"worker": 8192, "collaborator": 8192, "controller": 16384}
_NORMATIVE = re.compile(r"\b(?:must|never|always)\b|必须|禁止|不得|一律", re.I)
_BACKTICK = re.compile(r"`([^`\n]+)`")
_RULE_REF = re.compile(r"\brule:([A-Za-z0-9][A-Za-z0-9_.-]{0,127})\b")
_PATHISH = re.compile(r"(?:/|\\|^\.?\.?/|\.(?:py|toml|md|txt|json|yaml|yml|sh|js|ts)$)")


class RuleMetadataError(ValueError):
    """A rule cannot be stored with the requested governance metadata."""

    def __init__(self, message: str, *, failed_gate: str | None = None):
        super().__init__(message)
        self.failed_gate = failed_gate
        self.details = {"failed_gate": failed_gate} if failed_gate else {}


def validate_metadata(
    *,
    rule_class: str | None,
    domains: list[str] | None,
    kind: str | None,
    enforced_by: str | None,
    source: str | None,
    evidence_at: str | None,
) -> dict[str, Any]:
    """Validate optional metadata, returning only supplied fields.

    Missing metadata is intentionally accepted for backwards compatibility;
    ``lint`` gives those records a useful migration warning.
    """
    value: dict[str, Any] = {}
    if rule_class is not None:
        if rule_class not in {"always", "domain"}:
            raise RuleMetadataError("class must be always or domain")
        value["class"] = rule_class
    if domains is not None:
        if (
            not isinstance(domains, list)
            or len(domains) > 32
            or any(
                not isinstance(item, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", item)
                for item in domains
            )
        ):
            raise RuleMetadataError("domains must be a list of short labels")
        value["domains"] = list(dict.fromkeys(domains))
    if rule_class == "domain" and not value.get("domains"):
        raise RuleMetadataError("domain rules require at least one domain")
    if kind is not None:
        if kind not in {"judgement", "enforced"}:
            raise RuleMetadataError("kind must be judgement or enforced")
        value["kind"] = kind
    if enforced_by is not None:
        if not isinstance(enforced_by, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", enforced_by
        ):
            raise RuleMetadataError("enforced_by must be a check id")
        value["enforced_by"] = enforced_by
    if kind == "enforced" and not enforced_by:
        raise RuleMetadataError("enforced rules require enforced_by")
    if source is not None:
        if not isinstance(source, str) or not source.strip() or len(source) > 2048:
            raise RuleMetadataError("source must be non-empty and at most 2048 characters")
        value["source"] = source
    if evidence_at is not None:
        try:
            parsed = date.fromisoformat(evidence_at)
        except (TypeError, ValueError) as exc:
            raise RuleMetadataError("evidence_at must be an ISO date") from exc
        if parsed.isoformat() != evidence_at:
            raise RuleMetadataError("evidence_at must be an ISO date")
        value["evidence_at"] = evidence_at
    return value


def _git(root: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def check_registry(data_root, project_id: str) -> dict[str, dict[str, Any]]:
    """Read check IDs from the immutable integration ref.

    ``[[check]]`` is the governance format.  ``[[checklist]]`` and ``verify``
    are accepted as compatibility aliases for projects on older policies.
    """
    from .verification_gate import integration_source, POLICY_FILE

    root, ref = integration_source(data_root, project_id)
    if not root or not ref:
        return {}
    # `<rev>:<path>` peels the ref to its commit itself; one call answers both.
    raw = _git(Path(root), "show", f"{ref}:{POLICY_FILE}")
    if raw is None:
        return {}
    try:
        document = tomllib.loads(raw)
    except tomllib.TOMLDecodeError:
        return {}
    result: dict[str, dict[str, Any]] = {}
    for key in ("check", "checklist", "verify"):
        for item in document.get(key) or []:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str):
                continue
            result[item["id"]] = item
    return result


def _all_rules(data_root, project_id: str) -> list[dict[str, Any]]:
    from .rules_delivery import _directory

    merged: dict[str, dict[str, Any]] = {}
    for scope in ("global", "project"):
        path = _directory(data_root, project_id, scope) / "rules.json"
        if path.exists():
            for row in json.loads(path.read_text(encoding="utf-8")):
                merged[row["rule_id"]] = {**row, "scope": scope}
    return sorted(merged.values(), key=lambda row: row["rule_id"])


def _policy_path(data_root, project_id: str) -> Path:
    return project_data_dir(Path(data_root or default_data_root()), project_id) / "rule-policy.json"


def all_rules_policy(data_root, project_id: str) -> bool:
    path = _policy_path(data_root, project_id)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return bool(isinstance(value, dict) and value.get("all_rules"))


def set_all_rules_policy(data_root, project_id: str, enabled: bool = True) -> dict[str, Any]:
    path = _policy_path(data_root, project_id)
    with _locked(path):
        value = {"all_rules": bool(enabled), "updated_at": datetime.now(UTC).isoformat()}
        _atomic_write(path, value)
    return value


def _task_domains(
    data_root, project_id: str, task_id: str | None, *, ledger: dict[str, Any] | None = None
) -> set[str]:
    if not task_id:
        return set()
    if ledger is None:
        ledger = _load_ledger(Path(data_root or default_data_root()), project_id)
    task = next((item for item in ledger.get("tasks", []) if item["task_id"] == task_id), None)
    if not task:
        raise ValueError("task_id does not exist")
    details = ledger.get("task_details", {}).get(task_id, {})
    explicit = details.get("domains")
    if explicit:
        return set(explicit)
    domains = {task.get("lane_id")} - {None, ""}
    milestone = details.get("milestone_id")
    if milestone:
        domains.add(milestone)
    return domains


def _role_match(row: dict[str, Any], role: str) -> bool:
    audience = row.get("audience", "all")
    aliases = {"collaborator": {"collaborator", "reviewer"}}
    accepted = aliases.get(role, {role})
    return audience in {"all", *accepted} or str(audience).startswith("lane:")


def _line(row: dict[str, Any]) -> str:
    return f"[{row.get('audience', 'all')}] {row['rule_id']}: {row['text']}"


def _render(rows: list[dict[str, Any]]) -> tuple[str, int]:
    text = "\n".join(_line(row) for row in rows)
    if text:
        text += "\n"
    return text, len(text.encode("utf-8"))


def context(
    data_root,
    *,
    project_id: str,
    role: str,
    task_id: str | None = None,
    domains: list[str] | None = None,
    budget: int | None = None,
    ledger: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The rules a role receives for a card.

    A caller that already loaded the ledger passes it; the card's domains are
    then read from it instead of parsing the ledger again.
    """
    if role not in ROLE_BUDGETS:
        raise ValueError("role must be worker, collaborator or controller")
    budget = ROLE_BUDGETS[role] if budget is None else budget
    if not isinstance(budget, int) or budget < 128:
        raise ValueError("rule context budget must be at least 128 bytes")
    task_domains = set(domains or ()) or _task_domains(
        data_root, project_id, task_id, ledger=ledger
    )
    checks = check_registry(data_root, project_id)
    active = [row for row in _all_rules(data_root, project_id) if row.get("status") == "active"]
    fallback = all_rules_policy(data_root, project_id)
    included: list[dict[str, Any]] = []
    cuts: list[dict[str, str]] = []
    always: list[dict[str, Any]] = []
    domain_rows: list[dict[str, Any]] = []
    for row in active:
        rid = row["rule_id"]
        if not fallback and not _role_match(row, role):
            cuts.append({"rule_id": rid, "reason": "role not matched"})
            continue
        if row.get("kind") == "enforced" and row.get("enforced_by") in checks:
            cuts.append({"rule_id": rid, "reason": "enforced by check"})
            continue
        klass = row.get("class") or "always"
        lane_rule = str(row.get("audience", "")).startswith("lane:")
        if not fallback and lane_rule and row.get("audience", "")[5:] not in task_domains:
            cuts.append({"rule_id": rid, "reason": "domain not matched"})
            continue
        if not fallback and klass == "domain" and not (set(row.get("domains") or ()) & task_domains):
            cuts.append({"rule_id": rid, "reason": "domain not matched"})
            continue
        (domain_rows if klass == "domain" or lane_rule else always).append(row)
    always.sort(key=lambda row: row["rule_id"])
    domain_rows.sort(key=lambda row: row["rule_id"])
    # Over-budget rules are still delivered.  Dropping rules by id order is
    # arbitrary and silent; the overflow is reported and lint asks for a trim.
    included.extend(always)
    always_included = list(always)
    included.extend(domain_rows)
    included.sort(key=lambda row: row["rule_id"])
    text, used_bytes = _render(included)
    always_text, always_bytes = _render(always_included)
    domain_included = [row for row in included if (row.get("class") or "always") == "domain"]
    domain_text, domain_bytes = _render(domain_included)
    lane_included = [row for row in included if str(row.get("audience", "")).startswith("lane:")]
    lane_text, lane_bytes = _render(lane_included)
    digest = hashlib.sha256(
        json.dumps(active, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    return {
        "project_id": project_id,
        "role": role,
        "task_id": task_id,
        "domains": sorted(task_domains),
        "budget": budget,
        "bytes": used_bytes,
        "always_bytes": always_bytes,
        "domain_bytes": domain_bytes,
        "lane_bytes": lane_bytes,
        "text": text,
        "always_text": always_text,
        "domain_text": domain_text,
        "lane_text": lane_text,
        "included_rules": included,
        "included_ids": [row["rule_id"] for row in included],
        "cut_ids": cuts,
        "rules_digest": digest,
        "all_rules": fallback,
        "over_budget": used_bytes > budget or (not fallback and always_bytes > budget // 2),
    }


_COPY_LIMIT = 200


def _is_copy_candidate(name: str) -> bool:
    return Path(name).name in {"AGENTS.md", "CLAUDE.md"} or name.endswith(".txt")


def _batch_read(root: Path, ref: str, names: list[str]) -> dict[str, str]:
    """Read several blobs at ``ref`` with one ``git cat-file --batch``."""
    if not names:
        return {}
    request = "".join(f"{ref}:{name}\n" for name in names).encode("utf-8")
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "cat-file", "--batch"],
            input=request, capture_output=True, timeout=60, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if result.returncode != 0:
        return {}
    out, position, contents = result.stdout, 0, {}
    for name in names:
        end = out.find(b"\n", position)
        if end < 0:
            break
        header = out[position:end].split()
        position = end + 1
        if len(header) != 3 or header[1] != b"blob":
            continue
        size = int(header[2])
        blob = out[position : position + size]
        position += size + 1
        if size <= 1_048_576:
            contents[name] = blob.decode("utf-8", errors="replace")
    return contents


def _repo_snapshot(
    data_root, project_id: str, root: str | Path | None = None
) -> tuple[Path | None, set[str], dict[str, str]]:
    """Tracked names at the integration ref, plus the few files that could copy rules.

    One ``ls-tree`` lists the names; only AGENTS.md, CLAUDE.md and ``.txt``
    files are read, so lint stays fast on large repositories.
    """
    registration = next((p for p in list_projects(data_root) if p["project_id"] == project_id), None)
    if root is None or str(root) == ".":
        root = registration.get("control_root") if registration else None
    if not root:
        return None, set(), {}
    checkout = Path(root)
    from .verification_gate import integration_source

    authority, ref = integration_source(data_root, project_id)
    source = Path(authority) if authority else checkout
    listing = _git(source, "ls-tree", "-r", "--name-only", ref or "HEAD")
    candidates: dict[str, str] = {}
    if listing:
        names = set(listing.splitlines())
        wanted = sorted(n for n in names if _is_copy_candidate(n))[:_COPY_LIMIT]
        candidates = _batch_read(source, ref or "HEAD", wanted)
        return checkout, names, candidates
    names = set()
    for path in checkout.rglob("*"):
        if len(names) >= 10000:
            break
        if ".git" in path.parts or not path.is_file():
            continue
        name = str(path.relative_to(checkout)).replace(os.sep, "/")
        names.add(name)
        if _is_copy_candidate(name) and len(candidates) < _COPY_LIMIT:
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                continue
            if len(content.encode("utf-8")) <= 1_048_576:
                candidates[name] = content
    return checkout, names, candidates


def _finding(rule_id: str, severity: str, code: str, message: str, fix: str, **extra: Any) -> dict[str, Any]:
    return {"rule_id": rule_id, "severity": severity, "code": code, "message": message, "fix": fix, **extra}


# Why each finding matters, one short fixed sentence per code.
WHY = {
    "missing-class": "without a class the rule is sent to every agent as always-on",
    "missing-domain": "a domain rule with no domains is never delivered",
    "enforced-check-missing": "the rule names a check that does not run, so nothing enforces it",
    "normative-without-check": "an unchecked must/never is only a request and fails silently",
    "stale-evidence": "old evidence may no longer justify the tokens the rule costs",
    "invalid-evidence-date": "staleness cannot be judged without a valid date",
    "restates-repo": "a restated file goes stale when the file changes",
    "dead-reference": "agents are sent to a path that does not exist",
    "unknown-rule-reference": "agents are sent to a rule that is not delivered",
    "duplicate": "two copies drift apart and both cost tokens",
    "near-duplicate": "overlapping copies drift apart and both cost tokens",
    "contradiction": "agents cannot follow both rules",
    "always-budget": "always-on rules ride along with every prompt and crowd out task context",
    "generated-copy": "a copied rule file drifts from the store and doubles the tokens",
}


def _entry_lines(text: str) -> dict[str, int]:
    """Line of each top-level entry's opening brace in a rules.json array."""
    decoder = json.JSONDecoder()
    lines: dict[str, int] = {}
    index = text.find("[")
    if index < 0:
        return lines
    index += 1
    while True:
        while index < len(text) and text[index] in " \t\r\n,":
            index += 1
        if index >= len(text) or text[index] == "]":
            return lines
        try:
            value, end = decoder.raw_decode(text, index)
        except ValueError:
            return lines
        if isinstance(value, dict) and isinstance(value.get("rule_id"), str):
            lines[value["rule_id"]] = text.count("\n", 0, index) + 1
        index = end


def _rule_locations(data_root, project_id: str) -> tuple[dict[str, tuple[str, int]], str]:
    """Where each effective rule is stored, and the rules.json for project-wide findings."""
    from .rules_delivery import _directory

    locations: dict[str, tuple[str, int]] = {}
    default = str(_directory(data_root, project_id, "project") / "rules.json")
    for scope in ("global", "project"):
        path = _directory(data_root, project_id, scope) / "rules.json"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if scope == "global" and not Path(default).exists():
            default = str(path)
        for rule_id, line in _entry_lines(text).items():
            locations[rule_id] = (str(path), line)
    return locations, default


def lint(data_root, *, project_id: str, strict: bool = False, root: str | Path | None = None) -> dict[str, Any]:
    rows = [row for row in _all_rules(data_root, project_id) if row.get("status") == "active"]
    checks = check_registry(data_root, project_id)
    repo_root, names, candidates = _repo_snapshot(data_root, project_id, root)
    findings: list[dict[str, str]] = []
    for row in rows:
        rid = row["rule_id"]
        if not row.get("class"):
            findings.append(_finding(rid, "warning", "missing-class", "missing class metadata", "set --class always or --class domain"))
        if row.get("class") == "domain" and not row.get("domains"):
            findings.append(_finding(rid, "warning", "missing-domain", "domain rule has no domains", "set one or more --domain labels"))
        if row.get("kind") == "enforced" and row.get("enforced_by") not in checks:
            findings.append(_finding(rid, "error", "enforced-check-missing", "enforced_by id is missing from the integration check registry", "add the check to continuity-checks.toml"))
        if row.get("kind") in {None, "judgement"} and _NORMATIVE.search(row.get("text", "")) and not row.get("enforced_by"):
            findings.append(_finding(rid, "warning", "normative-without-check", "normative rule without a check", "add enforced_by or rewrite as descriptive judgement"))
        evidence = row.get("evidence_at")
        if evidence:
            try:
                if date.fromisoformat(evidence) < date.today() - timedelta(days=90):
                    findings.append(_finding(rid, "warning", "stale-evidence", "evidence_at is older than 90 days", "record a current ablation or retire the rule"))
            except ValueError:
                findings.append(_finding(rid, "error", "invalid-evidence-date", "evidence_at is not an ISO date", "use YYYY-MM-DD"))
        for token in _BACKTICK.findall(row.get("text", "")):
            if _RULE_REF.fullmatch(token):
                continue
            if token in names or (repo_root and (repo_root / token).exists()):
                findings.append(_finding(rid, "warning", "restates-repo", "restates repo content; reference the check instead", "reference the check instead of the path"))
            elif _PATHISH.search(token) and not token.startswith(("http://", "https://")):
                findings.append(_finding(rid, "error", "dead-reference", f"backticked repo path does not exist: {token}", "remove it or update the path"))
        for reference in _RULE_REF.findall(row.get("text", "")):
            target = next((item for item in rows if item["rule_id"] == reference), None)
            if target is None or target.get("status") == "retired":
                findings.append(_finding(rid, "error", "unknown-rule-reference", f"rule:{reference} references an unknown or retired rule", "update the rule reference"))
    normalized: dict[str, str] = {}
    for row in rows:
        normalized[row["rule_id"]] = " ".join(row.get("text", "").casefold().split())
    ids = list(normalized)
    for index, left_id in enumerate(ids):
        left = normalized[left_id]
        left_words = left.split()
        left_shingles = {" ".join(left_words[i : i + 3]) for i in range(max(1, len(left_words) - 2))}
        for right_id in ids[index + 1 :]:
            right = normalized[right_id]
            if left == right:
                findings.append(_finding(right_id, "warning", "duplicate", f"duplicates active rule {left_id}", "retire one copy"))
                continue
            right_words = right.split()
            right_shingles = {" ".join(right_words[i : i + 3]) for i in range(max(1, len(right_words) - 2))}
            similarity = len(left_shingles & right_shingles) / max(1, len(left_shingles | right_shingles))
            if similarity >= 0.8:
                findings.append(_finding(right_id, "warning", "near-duplicate", f"near-duplicates active rule {left_id}", "merge or retire the overlapping rule"))
            left_subject = re.sub(r"\b(?:never|always)\b", "", left)
            right_subject = re.sub(r"\b(?:never|always)\b", "", right)
            if left_subject.strip() == right_subject.strip() and ("never" in left or "always" in left) and ("never" in right or "always" in right) and ("never" in left) != ("never" in right):
                findings.append(_finding(right_id, "warning", "contradiction", f"contradicts active rule {left_id}", "remove the contradiction or add a check"))
    for role, budget in ROLE_BUDGETS.items():
        role_rows = [row for row in rows if (row.get("class") or "always") != "domain" and _role_match(row, role)]
        _, used = _render(role_rows)
        if used > budget // 2:
            findings.append(_finding("__always__", "warning", "always-budget", f"always-set exceeds the {role} budget half ({used} > {budget // 2} bytes)", "split rules into domains or shorten the always set"))
    copies = []
    rule_texts = [row["text"] for row in rows]
    for name, content in candidates.items():
        if sum(text in content for text in rule_texts) >= 3:
            copies.append(name)
    for name in copies:
        content = candidates[name]
        line = next(
            (
                number
                for number, text in enumerate(content.splitlines(), 1)
                if any(rule.strip() and rule.strip() in text for rule in rule_texts)
            ),
            1,
        )
        findings.append(_finding(
            "__project__", "error", "generated-copy", f"generated copy of rules: {name}",
            "delete the copy and use rules context",
            path=str(repo_root / name) if repo_root else name, line=line,
        ))
    locations, default_path = _rule_locations(data_root, project_id)
    for item in findings:
        if "path" not in item:
            item["path"], item["line"] = locations.get(item["rule_id"], (default_path, 1))
        item["why"] = WHY.get(item["code"], "")
    findings.sort(key=lambda item: (item["rule_id"], item["severity"], item["code"]))
    return {"project_id": project_id, "findings": findings, "errors": sum(item["severity"] == "error" for item in findings), "warnings": sum(item["severity"] == "warning" for item in findings), "strict": strict, "clean": not findings, "repo_root": str(repo_root) if repo_root else None}


_PROJECT_WIDE = {"__always__": "always-on set", "__project__": "project"}


def format_lint(value: dict[str, Any]) -> str:
    """``path:line: severity [code] rule ID: message; fix: ...; why: ...`` plus a summary."""
    lines = []
    for item in value.get("findings", []):
        subject = _PROJECT_WIDE.get(item["rule_id"]) or f"rule {item['rule_id']}"
        why = item.get("why") or WHY.get(item["code"], "")
        lines.append(
            f"{item.get('path', 'rules')}:{item.get('line', 1)}: {item['severity']} [{item['code']}] "
            f"{subject}: {item['message']}; fix: {item['fix']}" + (f"; why: {why}" if why else "")
        )
    lines.append(f"{value.get('errors', 0)} errors, {value.get('warnings', 0)} warnings")
    return "\n".join(lines) + "\n"
