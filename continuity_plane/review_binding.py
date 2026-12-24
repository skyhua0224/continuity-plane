"""Reviews bound to the commit they judged (verification_gate VI-4).

A review card keeps ``subject_task``, ``subject_commit`` and ``diff_base`` in
its ``task_details``. Its body carries a bounded ``git diff --stat`` from the
diff base and the checklist items the diff triggers, read from the policy at
the integration ref. When the reviewer files a report, the verdict is appended
to the reviewed card's ``task_details["reviews"]`` (the last 16), where
``verification_gate.completion_gaps`` reads it. A record keeps the commit it
judged, so a new commit on the reviewed card makes the review stale.

The diff is computed in the authority repository between the merge-base of
the integration ref and the reviewed commit, so the reviewer sees the change
integration would receive.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .collaboration_registry import (
    _atomic_write,
    _ledger_path,
    _load_ledger,
    _locked,
    _now,
    _record_change,
    default_data_root,
)
from .reconcile import _ACCEPT, _NOT_ACCEPT
from .verification_gate import (
    POLICY_FILE,
    _git,
    _short,
    integration_source,
    load_policy,
    matches,
    same_commit,
)

MAX_REVIEWS = 16
MAX_CHECKLIST_ITEMS = 10
MAX_STAT_LINES = 40
MAX_STAT_BYTES = 4000
BODY_LIMIT = 32768
MAX_VERDICT_CORRECTIONS = 2
MAX_VERDICT_FINDINGS = 256
_MAX_VERDICT_REASON_CHARS = 512
VERDICTS = ("accept", "changes-needed", "reject")
# A review card in one of these states is under way; the review it asks for
# already exists and a second request returns it.
OPEN_STATUSES = frozenset({"queued", "active", "dispatched", "blocked"})
_VERDICT_LINE = re.compile(
    r"^\s*(?:[#>*_\s]*verdict\**\s*[:：]\s*\**\s*)(accept|changes[-_ ]needed|reject)\b",
    re.IGNORECASE,
)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.IGNORECASE | re.DOTALL)


# ---------------------------------------------------------------- cards


def card(data_root, project_id, task_id):
    """One card with its details: {"task": task, "details": details}, or None."""
    from .collaboration_registry import load_task_record

    return load_task_record(data_root or default_data_root(), project_id=project_id, task_id=task_id)


def fresh_review_id(data_root, project_id, subject_task):
    """A review card id for subject_task that no existing card holds."""
    base = f"review-{subject_task}-{datetime.now(timezone.utc):%m%d%H%M%S}"
    candidate, serial = base, 0
    while card(data_root, project_id, candidate) is not None:
        serial += 1
        candidate = f"{base}-{serial}"
    return candidate


def existing_review(data_root, project_id, subject_task, commit):
    """The review that already covers subject_task at commit, or None.

    The latest recorded verdict counts, and so does a review card that is still
    open and bound to the same commit. Cards without a commit are never
    covered: there is nothing to bind a second review to.
    """
    if not commit:
        return None
    ledger = _load_ledger(Path(data_root or default_data_root()), project_id)
    details = ledger.get("task_details", {})
    reviews = (details.get(subject_task) or {}).get("reviews") or []
    if reviews and same_commit(reviews[-1].get("subject_commit"), commit):
        return {
            "review_task_id": reviews[-1]["review_task_id"],
            "verdict": reviews[-1].get("verdict"),
            "recorded": True,
        }
    for task in ledger["tasks"]:
        binding = details.get(task["task_id"]) or {}
        if (
            binding.get("subject_task") == subject_task
            and task["status"] in OPEN_STATUSES
            and same_commit(binding.get("subject_commit"), commit)
        ):
            return {"review_task_id": task["task_id"], "verdict": None, "recorded": False}
    return None


def attach(data_root, project_id, review_id, binding):
    """Store the review binding (subject_task, subject_commit, diff_base) on the card."""
    root = Path(data_root or default_data_root())
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        ledger.setdefault("task_details", {}).setdefault(review_id, {}).update(binding)
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
        subject_task = binding.get("subject_task")
        task = next(
            (item for item in ledger.get("tasks", []) if item.get("task_id") == subject_task),
            None,
        )
        details = ledger.get("task_details", {}).get(subject_task, {})
        if task is not None and subject_task:
            from .verification_gate import record_review_submission

            attempt = ledger.get("execution_bindings", {}).get(subject_task, {}).get("attempt_id")
            observation = record_review_submission(
                root,
                project_id,
                task,
                details,
                actor=None,
                attempt_id=attempt,
                review_task_id=review_id,
            )
            details["evidence_bundle"] = observation["bundle"]
            ledger["updated_at"] = _now()
            _atomic_write(path, ledger)


# ---------------------------------------------------------------- the change


def diff_base(data_root, project_id, commit):
    """Merge-base of the integration ref and commit in the authority repository, or None."""
    repo, ref = integration_source(data_root, project_id)
    if not repo or not commit:
        return None
    return (_git(repo, "merge-base", ref, commit) or "").strip() or None


def _added_lines(diff_text):
    return [
        line[1:]
        for line in diff_text.splitlines()
        if line.startswith("+") and not line.startswith("+++ ")
    ]


def bounded_stat(text):
    """git diff --stat output cut to MAX_STAT_LINES lines and MAX_STAT_BYTES bytes.

    The summary line git prints last is kept when file lines are dropped.
    """
    lines = text.splitlines()
    if len(lines) > MAX_STAT_LINES:
        omitted = len(lines) - MAX_STAT_LINES
        lines = lines[: MAX_STAT_LINES - 2] + [f"... {omitted} more files"] + lines[-1:]
    stat = "\n".join(lines)
    encoded = stat.encode("utf-8")
    if len(encoded) > MAX_STAT_BYTES:
        stat = encoded[:MAX_STAT_BYTES].decode("utf-8", "ignore") + "\n..."
    return stat


def _specificity(item):
    """Higher is more specific: both triggers beat one, paths beat a bare pattern,
    an exact path beats a glob; ties keep policy order."""
    paths, pattern = item["paths"], item["pattern"]
    return (
        bool(paths) + bool(pattern),
        bool(paths),
        not any("*" in p or "?" in p for p in paths),
    )


def checklist_matches(checklist, files, added_lines):
    """Checklist items a change triggers, most specific first.

    ``paths`` must match a changed file and ``pattern`` must match one of the
    added lines; an item that gives both needs both.
    """
    matched = []
    for item in checklist:
        if item["paths"] and not any(matches(path, item["paths"]) for path in files):
            continue
        if item["pattern"] and not any(
            re.search(item["pattern"], line) for line in added_lines
        ):
            continue
        matched.append(item)
    return sorted(matched, key=_specificity, reverse=True)


def prepare_review(data_root, project_id, subject_task, commit):
    """What a new review of subject_task at commit is bound to and shown.

    Returns subject_task, subject_commit, diff_base (None when the commit is
    not in the authority repository, in which case there is no diff), the
    bounded stat, the matched checklist items (at most MAX_CHECKLIST_ITEMS)
    and how many matched in total.
    """
    repo, ref = integration_source(data_root, project_id)
    binding = {
        "subject_task": subject_task,
        "subject_commit": commit,
        "diff_base": None,
        "integration_ref": ref,
        "stat": None,
        "checklist": [],
        "checklist_matched": 0,
        "checklist_total": 0,
    }
    base = diff_base(data_root, project_id, commit)
    if not base:
        if commit:
            binding["note"] = (
                "the commit is not in the authority repository, so the review has no diff "
                "or checklist; it still binds to the commit"
            )
        else:
            binding["note"] = (
                "the card has no commit (allow_no_commit), so the review binds to nothing "
                "and goes stale as soon as the card records a commit"
            )
        return binding
    binding["diff_base"] = base
    range_ = f"{base}..{commit}"
    binding["stat"] = bounded_stat(
        _git(repo, "diff", "--stat=160", "--no-color", range_, timeout=120) or ""
    )
    files = (
        _git(repo, "diff", "--name-only", "--no-renames", range_, timeout=120) or ""
    ).splitlines()
    added = _added_lines(
        _git(repo, "diff", "-U0", "--no-color", "--no-renames", range_, timeout=120) or ""
    )
    policy = load_policy(data_root, project_id)
    matched = checklist_matches(policy["checklist"], files, added)
    binding["checklist"] = [
        {key: item[key] for key in ("id", "check", "source")}
        for item in matched[:MAX_CHECKLIST_ITEMS]
    ]
    binding["checklist_matched"] = len(matched)
    binding["checklist_total"] = len(policy["checklist"])
    return binding


# ---------------------------------------------------------------- the card body


def _clip(text, limit):
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[: max(0, limit - 4)].decode("utf-8", "ignore") + "\n..."


def body_for(binding, brief):
    """The review card body: the brief, the reviewed commit, diff and checklist."""
    commit, base = binding["subject_commit"], binding["diff_base"]
    subject = binding["subject_task"]
    head = f"Review card `{subject}` in this project.\n\n"
    lines = ["## Reviewed commit", ""]
    lines.append(f"- subject_task: `{subject}`")
    lines.append(
        f"- subject_commit: `{commit or 'none; the card had no commit (allow_no_commit)'}`"
    )
    if base:
        lines.append(
            f"- diff_base: `{base}` (merge-base with `{binding['integration_ref']}`)"
        )
        lines.append(f"- diff: `git diff --stat {_short(base)}..{_short(commit)}`")
    else:
        lines.append(f"- diff_base: none; {binding['note']}")
    lines += ["", "## Diff", "", "```", binding["stat"] or "(no changes)", "```", ""]
    if not base:
        lines += ["No checklist could be matched without a diff.", ""]
        return _body(head, lines, brief)
    lines += [f"## Checklist ({POLICY_FILE} at the integration ref)", ""]
    matched = binding["checklist_matched"]
    if not binding["checklist_total"]:
        lines.append("The policy has no checklist items.")
    elif not matched:
        lines.append(
            f"None of the {binding['checklist_total']} checklist items is triggered by this diff."
        )
    else:
        more = matched - len(binding["checklist"])
        lines.append(
            f"{matched} of {binding['checklist_total']} checklist items are triggered by "
            "this diff; check each against the diff above."
            + (f" {more} more matched and are not listed." if more > 0 else "")
        )
        lines.append("")
        for number, item in enumerate(binding["checklist"], 1):
            source = f" (source: {item['source']})" if item["source"] else ""
            lines.append(f"{number}. **{item['id']}** — {item['check']}{source}")
    lines += [
        "",
        "## Verdict",
        "",
        "Start the report with `Verdict: accept` or `Verdict: changes-needed`, then rank "
        "the findings by severity. The verdict is recorded on `"
        + subject
        + f"` as the verdict for commit `{_short(commit) or 'none'}`. When `{subject}` has "
        "moved to a newer commit, say so: this review then counts as stale for that commit.",
    ]
    return _body(head, lines, brief)


def _body(head, lines, brief):
    # The brief is the only unbounded part; shrink it so the body stays storable.
    tail = "\n\n" + "\n".join(lines)
    budget = BODY_LIMIT - len(head.encode("utf-8")) - len(tail.encode("utf-8"))
    return head + _clip(brief, budget) + tail


# ---------------------------------------------------------------- the verdict


def _extract_verdict_json(text: str) -> tuple[dict | None, str | None]:
    """Find a JSON object carrying ``verdict`` in fenced blocks or raw text."""
    parse_error: str | None = None
    for block in _FENCED_JSON_RE.findall(text or ""):
        stripped = block.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except ValueError as exc:
            if "verdict" in stripped:
                parse_error = f"invalid JSON in verdict block: {exc}"
            continue
        if isinstance(parsed, dict) and "verdict" in parsed:
            return parsed, None
    body = text or ""
    lines = body.splitlines()
    if lines and lines[0].startswith("# Report:"):
        body = "\n".join(lines[1:])
    decoder = json.JSONDecoder()
    for index, ch in enumerate(body):
        if ch != "{":
            continue
        try:
            parsed, _ = decoder.raw_decode(body, index)
        except ValueError:
            continue
        if isinstance(parsed, dict) and "verdict" in parsed:
            return parsed, None
    return None, parse_error or (
        "missing JSON verdict block; include a ```json block with "
        '{"verdict": "accept"|"changes-needed"|"reject", '
        '"findings": [{"severity": "...", "file": "...", "line": 1, "summary": "..."}], '
        '"not_verified": ["..."]}'
    )


def validate_verdict_block(text: str) -> tuple[dict | None, str | None]:
    """Validate the structured JSON verdict block for mode=review cards.

    Returns ``(normalized_dict, None)`` when valid or ``(None, error_message)``
    when missing or malformed.
    """
    obj, err = _extract_verdict_json(text)
    if obj is None:
        return None, err
    verdict = obj.get("verdict")
    if not isinstance(verdict, str) or verdict not in VERDICTS:
        return None, (
            f"verdict must be one of {', '.join(VERDICTS)}; got {verdict!r}"
        )
    findings = obj.get("findings")
    if not isinstance(findings, list):
        return None, "findings must be a list of {severity, file, line?, summary} objects"
    if len(findings) > MAX_VERDICT_FINDINGS:
        return None, f"findings exceeds {MAX_VERDICT_FINDINGS} entries"
    norm_findings = []
    for index, item in enumerate(findings):
        if not isinstance(item, dict):
            return None, f"findings[{index}] must be an object"
        severity = item.get("severity")
        file_path = item.get("file")
        summary = item.get("summary")
        if not isinstance(severity, str) or not severity.strip():
            return None, f"findings[{index}].severity must be a non-empty string"
        if not isinstance(file_path, str) or not file_path.strip():
            return None, f"findings[{index}].file must be a non-empty string"
        if not isinstance(summary, str) or not summary.strip():
            return None, f"findings[{index}].summary must be a non-empty string"
        norm = {
            "severity": severity.strip(),
            "file": file_path.strip(),
            "summary": summary.strip(),
        }
        if "line" in item and item["line"] is not None:
            line = item["line"]
            if type(line) is not int or line < 1:
                return None, f"findings[{index}].line must be a positive integer"
            norm["line"] = line
        machine_checkable = item.get("machine_checkable", False)
        if type(machine_checkable) is not bool:
            return None, f"findings[{index}].machine_checkable must be a boolean"
        norm["machine_checkable"] = machine_checkable
        check_id = item.get("check_id")
        evidence_ref = item.get("evidence_ref")
        if check_id is not None and (
            not isinstance(check_id, str) or not check_id.strip()
        ):
            return None, f"findings[{index}].check_id must be a non-empty string"
        if evidence_ref is not None and (
            not isinstance(evidence_ref, str) or not evidence_ref.strip()
        ):
            return None, f"findings[{index}].evidence_ref must be a non-empty string"
        if machine_checkable and (check_id is None or evidence_ref is None):
            return None, (
                f"findings[{index}] machine_checkable findings require check_id and evidence_ref"
            )
        if check_id is not None:
            norm["check_id"] = check_id.strip()
        if evidence_ref is not None:
            norm["evidence_ref"] = evidence_ref.strip()
        norm_findings.append(norm)
    not_verified = obj.get("not_verified")
    if not isinstance(not_verified, list) or any(
        not isinstance(entry, str) or not entry.strip() for entry in not_verified
    ):
        return None, "not_verified must be a list of non-empty strings"
    return (
        {
            "verdict": verdict,
            "findings": norm_findings,
            "not_verified": [entry.strip() for entry in not_verified],
        },
        None,
    )


def parse_verdict(text):
    """The verdict a review report states (VERDICTS), or None when it states none.

    A valid JSON verdict block takes precedence. Otherwise, a line reading
    ``Verdict: accept``, ``Verdict: changes-needed`` or ``Verdict: reject``
    (any case; a heading or markdown emphasis around the word is fine) decides;
    the first such line wins. report_final opens the stored report with a
    ``# Report:`` title, which is skipped. Without such a line the convention
    reconcile reads applies: changes-needed when the text asks for changes or
    rejects, otherwise accept when it says accept.
    """
    structured, _ = validate_verdict_block(text or "")
    if structured is not None:
        return structured["verdict"]
    lines = (text or "").splitlines()
    if lines and lines[0].startswith("# Report:"):
        lines = lines[1:]
    for line in lines:
        found = _VERDICT_LINE.match(line)
        if found:
            return found.group(1).lower().replace("_", "-").replace(" ", "-")
    if _NOT_ACCEPT.search(text or ""):
        return "changes-needed"
    return "accept" if _ACCEPT.search(text or "") else None


def check_review_verdict_for_report(
    data_root,
    project_id: str,
    task_id: str,
    text: str,
    *,
    status: str = "ready-for-review",
    actor: str | None = None,
) -> dict:
    """Validate a mode=review card's report verdict with bounded corrections.

    At most ``MAX_VERDICT_CORRECTIONS`` (2) correction requests are recorded
    before the card must be blocked with the reason.
    """
    root = Path(data_root or default_data_root())
    from .collaboration_registry import load_task_record

    record = load_task_record(root, project_id=project_id, task_id=task_id)
    task = record["task"] if record else None
    if task is None or task.get("mode") != "review" or status == "blocked":
        return {"required": False, "valid": True}
    structured, error = validate_verdict_block(text)
    if structured is not None:
        return {"required": True, "valid": True, "verdict": structured}

    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        task = next((item for item in ledger["tasks"] if item["task_id"] == task_id), None)
        if task is None or task.get("mode") != "review" or status == "blocked":
            return {"required": False, "valid": True}
        structured, error = validate_verdict_block(text)
        if structured is not None:
            return {"required": True, "valid": True, "verdict": structured}
        details = ledger.setdefault("task_details", {}).setdefault(task_id, {})
        used = int(details.get("verdict_corrections") or 0)
        if used < MAX_VERDICT_CORRECTIONS:
            used += 1
            details["verdict_corrections"] = used
            details["last_verdict_error"] = error
            ledger["updated_at"] = _now()
            _atomic_write(path, ledger)
            _record_change(
                root,
                project_id,
                "task.verdict-correction-requested",
                task_id,
                correction=used,
                max_corrections=MAX_VERDICT_CORRECTIONS,
                reason=str(error)[:_MAX_VERDICT_REASON_CHARS],
                actor=actor,
            )
            return {
                "required": True,
                "valid": False,
                "action": "correct",
                "correction": used,
                "max_corrections": MAX_VERDICT_CORRECTIONS,
                "remaining_corrections": MAX_VERDICT_CORRECTIONS - used,
                "reason": error,
            }
        return {
            "required": True,
            "valid": False,
            "action": "block",
            "correction": used,
            "max_corrections": MAX_VERDICT_CORRECTIONS,
            "reason": f"invalid review verdict after {MAX_VERDICT_CORRECTIONS} corrections: {error}",
        }


def record_verdict(ledger, review_id, task, details, *, text, status, actor):
    """Append a review card's verdict to the reviewed card and store on review card.

    The caller holds the ledger lock and writes the ledger afterwards. A report
    that finishes a review (any status but blocked) records its verdict.
    """
    subject_task = details.get("subject_task")
    is_review_mode = task.get("mode") == "review"
    if not subject_task and not is_review_mode:
        return None
    if status == "blocked":
        return None
    structured, _ = validate_verdict_block(text or "")
    verdict = structured["verdict"] if structured is not None else parse_verdict(text)
    if verdict is None:
        if not subject_task:
            return None
        # The report is still stored; the completion gate counts a review that
        # states no verdict as a gap rather than refusing the reviewer's report.
        verdict = "unstated"
    record = {
        "review_task_id": review_id,
        "subject_commit": details.get("subject_commit"),
        "verdict": verdict,
        "reviewer": actor or task.get("assignee"),
        "at": _now(),
    }
    if structured is not None:
        record["findings"] = structured["findings"]
        record["not_verified"] = structured["not_verified"]
    if subject_task:
        subject = ledger.setdefault("task_details", {}).setdefault(subject_task, {})
        subject["reviews"] = ((subject.get("reviews") or []) + [record])[-MAX_REVIEWS:]
    details["verdict"] = record
    return record


def record_report_viewed(
    data_root,
    project_id,
    *,
    actor,
    subject_task=None,
    job_id=None,
    report_digest,
    bytes_read=None,
    bytes=None,
    subject=None,
    redaction_state="unknown",
    event_id=None,
):
    """Record report metadata without copying report text into the journal."""
    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("actor is required")
    subject_task = subject_task or subject
    if subject_task is None and job_id is None:
        raise ValueError("subject_task or job_id is required")
    if not isinstance(report_digest, str) or re.fullmatch(r"[0-9a-f]{64}", report_digest) is None:
        raise ValueError("report_digest must be a SHA-256 digest")
    if bytes_read is None:
        bytes_read = bytes
    if type(bytes_read) is not int or bytes_read < 0:
        raise ValueError("bytes_read must be a non-negative integer")
    if not isinstance(redaction_state, str) or not redaction_state.strip():
        raise ValueError("redaction_state is required")
    from .collaboration_registry import _record_change

    stable_id = event_id or (
        f"report-viewed:{actor}:{subject_task or ''}:{job_id or ''}:{report_digest}"
    )
    return _record_change(
        data_root,
        project_id,
        "controller.report-viewed",
        subject_task,
        event_id=stable_id,
        actor=actor,
        subject_task=subject_task,
        job_id=job_id,
        report_digest=report_digest,
        bytes=bytes_read,
        redaction_state=redaction_state,
    )


def review_state(data_root, project_id, task, details):
    """What task show says about a card's review; None when there is none.

    On a reviewed card: the latest verdict and whether the card has since moved
    to another commit (``stale``). On a review card: whether the reviewed card
    moved past the commit it was bound to, or its own structured verdict.
    """
    subject_task = details.get("subject_task")
    verdict_obj = details.get("verdict") if isinstance(details.get("verdict"), dict) else {}
    if subject_task:
        subject = card(data_root, project_id, subject_task)
        current = subject["task"].get("commit") if subject else None
        stale = not same_commit(details.get("subject_commit"), current)
        out = {
            "state": "stale" if stale else "current",
            "stale": stale,
            "review_task_id": task["task_id"],
            "subject_task": subject_task,
            "subject_commit": details.get("subject_commit"),
            "verdict": verdict_obj.get("verdict"),
            "reviewer": verdict_obj.get("reviewer"),
            "at": verdict_obj.get("at"),
        }
        if "findings" in verdict_obj:
            out["findings"] = verdict_obj["findings"]
        if "not_verified" in verdict_obj:
            out["not_verified"] = verdict_obj["not_verified"]
        return out
    reviews = details.get("reviews") or []
    if not reviews:
        if verdict_obj.get("verdict"):
            out = {
                "state": verdict_obj["verdict"],
                "stale": False,
                "review_task_id": task["task_id"],
                "verdict": verdict_obj["verdict"],
                "reviewer": verdict_obj.get("reviewer"),
                "at": verdict_obj.get("at"),
            }
            if "findings" in verdict_obj:
                out["findings"] = verdict_obj["findings"]
            if "not_verified" in verdict_obj:
                out["not_verified"] = verdict_obj["not_verified"]
            return out
        return None
    latest = dict(reviews[-1])
    stale = not same_commit(latest.get("subject_commit"), task.get("commit"))
    latest["stale"] = stale
    latest["state"] = "stale" if stale else latest.get("verdict") or "unknown"
    return latest
