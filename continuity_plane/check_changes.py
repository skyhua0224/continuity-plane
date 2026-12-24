"""Guarded checks a job's commits changed (verification_gate VI-2).

Once a job's commits are in the authority repository, the diff from
``merge-base(integration ref, tip)`` to the tip is listed with
``--name-status -M``. Entries that modify, delete, rename, type-change or copy
a guarded path go on the card as ``check_changes`` and, when there are any,
into the journal as ``worker.checks-changed``. The guarded paths come from the
policy at the integration ref; the copy in the worker's checkout is never
read. An added file is a new check rather than a change to an existing one and
is never recorded. A job that changed nothing guarded is recorded with an
empty ``files`` list, so the completion gate can tell "checked, clean" from
"never checked".

See docs/architecture/verification-integrity.md.
"""

from __future__ import annotations

from .verification_gate import CHANGING_STATUSES, _git, load_policy, matches

MAX_JOURNAL_PATHS = 20
ACCEPT_COMMAND = (
    "continuity task update --project-id {project_id} --task-id {task_id} "
    '--accept-check-changes "<reason>" --actor <controller> --controller-token-file PATH'
)


def parse_name_status(text):
    """Entries of ``git diff --name-status -z`` as (status, path, old_path).

    A rename or copy names its old path first: ``R100\0old\0new\0``.
    """
    fields = (text or "").split("\x00")
    entries = []
    index = 0
    while index + 1 < len(fields) and fields[index]:
        status, path = fields[index], fields[index + 1]
        index += 2
        old_path = None
        if status[0] in "RC" and index < len(fields):
            old_path, path = path, fields[index]
            index += 1
        entries.append((status, path, old_path))
    return entries


def guarded_changes(entries, guarded):
    """The entries that change a guarded path, as the card stores them."""
    files = []
    for status, path, old_path in entries:
        letter = status[0]
        if letter not in CHANGING_STATUSES:
            continue  # an added file is a new check, never a changed one
        if not (matches(path, guarded) or (old_path and matches(old_path, guarded))):
            continue
        files.append(
            {"status": letter, "path": path, **({"old_path": old_path} if old_path else {})}
        )
    return files


def _tip(fetch):
    """(authority, full tip sha) of a fetch-back result; either may be None."""
    if not isinstance(fetch, dict):
        return None, None
    authority = fetch.get("authority")
    if not authority:
        return None, None
    if fetch.get("job_ref"):
        resolved = _git(authority, "rev-parse", "--verify", f"{fetch['job_ref']}^{{commit}}")
        resolved = (resolved or "").strip()
        if resolved:
            return authority, resolved
    verified = fetch.get("verified") or []
    return authority, (verified[0] if verified else None)


def record(data_root, project_id, task_id, fetch, *, job_id=None, dry_run=False):
    """Compute the check-change record for a fetched tip and store it; never raises.

    ``fetch`` is commit_fetch_back.fetch_back's result: the tip is the job ref
    or the first commit the fetch verified, and the diff runs in the authority
    repository. status is ``ok`` (compared and recorded), ``skipped`` (nothing
    to compare) or ``error`` (git or the ledger failed); ``reason`` says why
    for the last two. ``dry_run`` compares without storing or journaling.
    """
    from .collaboration_registry import _now, append_check_changes

    out = {"status": "skipped", "files": [], "commit": None, "base": None}
    try:
        authority, tip = _tip(fetch)
        if not tip:
            return {**out, "reason": "the fetch brought no commit to compare"}
        out["commit"] = tip
        policy = load_policy(data_root, project_id)
        integration = policy["source"].get("commit")
        if not integration:
            return {
                **out,
                "status": "error",
                "reason": f"integration ref {policy['source'].get('ref')} is not available",
            }
        base = (_git(authority, "merge-base", integration, tip) or "").strip()
        if not base:
            return {
                **out,
                "status": "error",
                "reason": f"no merge-base with the integration ref ({integration[:12]})",
            }
        out.update(status="ok", base=base)
        diff = _git(authority, "diff", "--name-status", "-M", "-z", base, tip)
        if diff is None:
            return {
                **out,
                "status": "error",
                "reason": f"git diff {base[:12]}..{tip[:12]} failed",
            }
        files = guarded_changes(parse_name_status(diff), policy["guarded"])
        out["files"] = files
        if dry_run:
            return out
        entry = {
            "commit": tip,
            "base": base,
            "files": files,
            "policy_commit": integration,
            "job_id": job_id,
            "recorded_at": _now(),
        }
        stored, appended = append_check_changes(
            data_root, project_id=project_id, task_id=task_id, record=entry
        )
        out.update(
            policy_commit=stored.get("policy_commit"),
            job_id=stored.get("job_id"),
            recorded_at=stored.get("recorded_at"),
        )
        if appended and files:
            _journal(data_root, project_id, task_id, stored)
        return out
    except Exception as exc:  # informational; the job result stands
        return {**out, "status": "error", "reason": str(exc)[:300]}


def _journal(data_root, project_id, task_id, stored):
    """Append ``worker.checks-changed``; the record on the card is the source of truth."""
    from pathlib import Path

    from .collaboration_registry import default_data_root
    from .execution_outbox import change

    try:
        change(
            Path(data_root) if data_root is not None else default_data_root(),
            project_id,
            "worker.checks-changed",
            task_id,
            commit=stored["commit"],
            base=stored["base"],
            policy_commit=stored.get("policy_commit"),
            job_id=stored.get("job_id"),
            file_count=len(stored["files"]),
            paths=[entry["path"] for entry in stored["files"][:MAX_JOURNAL_PATHS]],
        )
    except Exception:
        pass


def after_job(job, result, fetch):
    """Record guarded-path changes for a finished job; never raises.

    ``job`` carries data_root, project_id, task_id and job_id. ``result`` is
    the job's result; the diff needs only the fetched commits.
    """
    try:
        return record(
            job.get("data_root"),
            job.get("project_id"),
            job.get("task_id"),
            fetch,
            job_id=job.get("job_id"),
        )
    except Exception as exc:
        return {"status": "error", "files": [], "commit": None, "base": None, "reason": str(exc)[:300]}


def report_section(project_id, task_id, changes):
    """Markdown lines for ``worker report``: the guarded checks the latest job changed.

    ``changes`` is the card's ``check_changes`` list; nothing is printed when
    the job was never checked.
    """
    latest = (changes or [None])[-1]
    if not isinstance(latest, dict):
        return []
    lines = ["## Checks changed by this job", ""]
    commit = (latest.get("commit") or "")[:12]
    files = latest.get("files") or []
    if not files:
        lines.append(f"- none at {commit}: no guarded check was modified")
    for entry in files:
        renamed = f" (from {entry['old_path']})" if entry.get("old_path") else ""
        lines.append(f"- {entry.get('status')} {entry['path']}{renamed}")
    accepted = latest.get("accepted")
    if accepted:
        lines.append(f"- accepted by {accepted.get('by')}: {accepted.get('reason')}")
    elif files:
        lines += [
            "",
            "The completion gate holds this work until the controller accepts the change:",
            "",
            "    " + ACCEPT_COMMAND.format(project_id=project_id, task_id=task_id),
        ]
    return lines + [""]
