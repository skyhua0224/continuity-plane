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

import re
from datetime import datetime, timezone
from pathlib import Path

from .collaboration_registry import (
    _atomic_write,
    _ledger_path,
    _load_ledger,
    _locked,
    _now,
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
VERDICTS = ("accept", "changes-needed")
# A review card in one of these states is under way; the review it asks for
# already exists and a second request returns it.
OPEN_STATUSES = frozenset({"queued", "active", "dispatched", "blocked"})
_VERDICT_LINE = re.compile(
    r"^\s*(?:[#>*_\s]*verdict\**\s*[:：]\s*\**\s*)(accept|changes[-_ ]needed)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- cards


def card(data_root, project_id, task_id):
    """One card with its details: {"task": task, "details": details}, or None."""
    ledger = _load_ledger(Path(data_root or default_data_root()), project_id)
    task = next((item for item in ledger["tasks"] if item["task_id"] == task_id), None)
    if task is None:
        return None
    return {"task": task, "details": ledger.get("task_details", {}).get(task_id, {})}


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


def parse_verdict(text):
    """The verdict a review report states (VERDICTS), or None when it states none.

    A line reading ``Verdict: accept`` or ``Verdict: changes-needed`` (any
    case; a heading or markdown emphasis around the word is fine) decides; the
    first such line wins. report_final opens the stored report with a
    ``# Report:`` title, which is skipped. Without such a line the convention
    reconcile reads applies: changes-needed when the text asks for changes or
    rejects, otherwise accept when it says accept.
    """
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


def record_verdict(ledger, review_id, task, details, *, text, status, actor):
    """Append a review card's verdict to the reviewed card; None for other cards.

    The caller holds the ledger lock and writes the ledger afterwards. A report
    that finishes a review (any status but blocked) must state a verdict.
    """
    subject_task = details.get("subject_task")
    if not subject_task:
        return None
    verdict = parse_verdict(text)
    if verdict is None:
        if status == "blocked":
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
    subject = ledger.setdefault("task_details", {}).setdefault(subject_task, {})
    subject["reviews"] = ((subject.get("reviews") or []) + [record])[-MAX_REVIEWS:]
    details["verdict"] = record
    return record


def review_state(data_root, project_id, task, details):
    """What task show says about a card's review; None when there is none.

    On a reviewed card: the latest verdict and whether the card has since moved
    to another commit (``stale``). On a review card: whether the reviewed card
    moved past the commit it was bound to.
    """
    subject_task = details.get("subject_task")
    if subject_task:
        subject = card(data_root, project_id, subject_task)
        current = subject["task"].get("commit") if subject else None
        stale = not same_commit(details.get("subject_commit"), current)
        return {
            "state": "stale" if stale else "current",
            "stale": stale,
            "review_task_id": task["task_id"],
            "subject_task": subject_task,
            "subject_commit": details.get("subject_commit"),
            "verdict": (details.get("verdict") or {}).get("verdict"),
        }
    reviews = details.get("reviews") or []
    if not reviews:
        return None
    latest = dict(reviews[-1])
    stale = not same_commit(latest.get("subject_commit"), task.get("commit"))
    latest["stale"] = stale
    latest["state"] = "stale" if stale else latest.get("verdict") or "unknown"
    return latest
