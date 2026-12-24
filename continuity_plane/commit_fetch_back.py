"""Fetch a worker's reported commits back into the project authority repository.

A worker may finish in an isolated clone or a linked worktree. Its report names
a branch and commit ids that the authority repository (the project's registered
repository_root) may not contain yet. fetch_back copies those objects using
git fetch only, so it never pushes, never checks anything out, never touches
the working tree and never rewinds a branch that is checked out in any
worktree. Ref writes land in the job-scoped refs/continuity/<task>/<job>;
the card branch refs/heads/<branch> is fast-forwarded only when that is safe.
Success means "git cat-file -e <sha>^{commit}" succeeds in the authority
repository.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import time
from pathlib import Path

from .collaboration_registry import default_data_root, list_projects

_SHA = re.compile(r"(?<![0-9a-fA-F])([0-9a-f]{7,40})(?![0-9a-fA-F])")
_REF_INVALID = re.compile(r"[^A-Za-z0-9._-]")
_GIT_ENV_KEYS = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_COMMON_DIR",
        "GIT_PREFIX",
    }
)
# Presence of any of these under the git dir means a merge, cherry-pick or
# rebase is in progress; the card branch must then not be fast-forwarded.
_IN_PROGRESS_MARKERS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-merge",
    "rebase-apply",
)


def _git(checkout, *args, timeout=30):
    """Run one git command; returns (stdout, stderr, returncode)."""
    env = {key: value for key, value in os.environ.items() if key not in _GIT_ENV_KEYS}
    try:
        completed = subprocess.run(
            ["git", "-C", str(checkout), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git could not run: {exc}", None
    return completed.stdout.strip(), completed.stderr.strip(), completed.returncode


def _rev(checkout, spec):
    """The full commit id for a ref, HEAD or 7-40 char id, or None."""
    stdout, _, code = _git(checkout, "rev-parse", "--verify", f"{spec}^{{commit}}")
    return stdout if code == 0 and stdout else None


def _common_dir(checkout):
    stdout, _, code = _git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return str(Path(stdout).resolve()) if code == 0 and stdout else None


def _has_commit(checkout, sha):
    _, _, code = _git(checkout, "cat-file", "-e", f"{sha}^{{commit}}")
    return code == 0


def _ref_component(value):
    text = _REF_INVALID.sub("_", value or "")
    text = text.replace("..", "._")
    return text.strip(".") or "_"


def authority_repository(data_root, project_id):
    """The project's registered authority repository directory, or None."""
    for project in list_projects(data_root):
        if project.get("project_id") != project_id:
            continue
        candidates = list(project.get("repository_roots") or [])
        if project.get("control_root") not in candidates:
            candidates.append(project.get("control_root"))
        for value in candidates:
            if value and Path(value).is_dir():
                return str(Path(value).resolve())
    return None


def current_job_id(data_root, project_id, task_id):
    """The task's running/current job id, or None when it has no dispatch binding."""
    from .collaboration_registry import load_task_record
    from .execution_lifecycle import job_id_of

    try:
        record = load_task_record(
            Path(data_root or default_data_root()),
            project_id=project_id,
            task_id=task_id,
        )
        attempt = (record or {}).get("execution_binding", {}).get("attempt_id")
        return job_id_of(attempt) if attempt else None
    except (OSError, ValueError, KeyError):
        return None


def _in_progress(git_dir):
    if not git_dir:
        return None
    found = [name for name in _IN_PROGRESS_MARKERS if (Path(git_dir) / name).exists()]
    return found or None


def _checked_out_branch(checkout, branch):
    """True when branch is checked out in any worktree of the repository."""
    stdout, _, code = _git(checkout, "worktree", "list", "--porcelain", timeout=60)
    if code != 0:
        return None
    for line in (stdout or "").splitlines():
        if line.strip() == f"branch refs/heads/{branch}":
            return True
    return False


def _emit_failure(
    data_root,
    project_id,
    task_id,
    *,
    reason,
    branch=None,
    commit=None,
    job_id=None,
    authority=None,
    source=None,
):
    from .execution_outbox import change

    try:
        change(
            Path(data_root or default_data_root()),
            project_id,
            "worker.commits-fetch-failed",
            task_id,
            reason=reason,
            branch=branch,
            commit=commit,
            job_id=job_id,
            authority=authority,
            source=source,
        )
    except (OSError, ValueError, KeyError):
        pass


def _is_ancestor(checkout, older, newer):
    return _git(checkout, "merge-base", "--is-ancestor", older, newer)[2] == 0


def _is_published(checkout, sha):
    """True when a branch, remote-tracking branch or tag reaches sha."""
    stdout, _, code = _git(
        checkout, "for-each-ref", "--count=1", "--contains", sha,
        "refs/heads", "refs/remotes", "refs/tags", timeout=60,
    )
    return code == 0 and bool(stdout)


def _task_card(data_root, project_id, task_id):
    """The task card, or {} when it cannot be read."""
    from .collaboration_registry import load_task_record

    try:
        record = load_task_record(
            Path(data_root or default_data_root()),
            project_id=project_id,
            task_id=task_id,
        )
    except (OSError, ValueError, KeyError):
        return {}
    return (record or {}).get("task") or {}


def _index_locks(authority, branch, checkout):
    """A hint for each index.lock in the worker checkout or the branch worktree.

    Such a lock stops a merge or checkout there. It is reported, never removed.
    """
    places = [checkout] if checkout else []
    if authority and branch:
        stdout, _, _ = _git(authority, "worktree", "list", "--porcelain", timeout=60)
        worktree = None
        for line in (stdout or "").splitlines():
            if line.startswith("worktree "):
                worktree = line[len("worktree "):]
            elif line == f"branch refs/heads/{branch}":
                places.append(worktree)
    locks = {}
    for place in places:
        git_dir, _, code = _git(place, "rev-parse", "--absolute-git-dir")
        if code != 0:
            continue
        lock = Path(git_dir) / "index.lock"
        try:
            info = lock.stat()
        except OSError:
            continue
        age = max(0, int((time.time() - info.st_mtime) // 60))
        locks[str(lock)] = (
            f"index.lock: {lock} ({info.st_size} bytes, {age} min old); remove it only "
            "if it is empty, older than 10 minutes, no process has it open "
            "(check /proc/*/fd and running git processes with that cwd) and no other "
            "host or container may use the repository"
        )
    return list(locks.values())


def _dropped_commits(authority, checkout, tip, since):
    """Commits made on the checkout's HEAD since `since` that nothing holds now.

    Neither the task branch nor any branch, remote-tracking branch or tag has
    them. Originals replaced by an amend or a rebase are left out; a rebase is
    recognised by author time and subject, so a different commit on the branch
    that shares both hides one here.
    """
    stdout, _, _ = _git(
        checkout, "log", "-g", "-n", "500", "--date=unix",
        "--format=%H%x01%gd%x01%at%x01%s%x01%gs", "HEAD",
    )
    entries = [line.split("\x01") for line in (stdout or "").splitlines()]
    entries = [fields for fields in entries if len(fields) == 5]
    made, replaced = [], set()
    for index, (sha, selector, authored, subject, action) in enumerate(entries):
        if int(selector.rsplit("{", 1)[1].rstrip("}")) < int(since):
            break
        if action.startswith("commit (amend)") and index + 1 < len(entries):
            replaced.add(entries[index + 1][0])
        if action.startswith(("commit:", "commit (")):
            made.append((sha, f"{authored}\x01{subject}"))
    if not made:
        return []
    rewritten = set()
    if tip:
        stdout, _, _ = _git(authority, "log", "-n", "500", "--format=%at%x01%s", tip)
        rewritten = set((stdout or "").splitlines())
    return [
        sha
        for sha, key in made
        if sha not in replaced
        and key not in rewritten
        and not (tip and _is_ancestor(authority, sha, tip))
        and not _is_published(authority, sha)
    ]


def delivery_gap(
    data_root, project_id, task_id, *, branch, commits, heads=(), dropped=(),
    text=None, checkout=None,
):
    """Commits that should be on the task branch and are not, or None.

    `commits` are ids the run states as its own. `heads` are where a checkout
    ended up: one that a branch or tag holds is someone else's commit, not a
    lost one. An id only written in `text` counts when it is stacked on the task
    branch yet no branch or tag has it: a fast-forward that never happened.
    Without a task branch in the authority repository, being on any branch
    counts as delivered. `dropped` (see _dropped_commits) is listed apart.
    """
    authority = authority_repository(data_root, project_id)
    tip = _rev(authority, f"refs/heads/{branch}") if authority and branch else None
    missing = []
    for value in filter(None, commits):
        full = _rev(authority, value) if authority else None
        delivered = full and (
            _is_ancestor(authority, full, tip) if tip else _is_published(authority, full)
        )
        if not delivered:
            missing.append(full or value)
    for value in filter(None, heads):
        full = _rev(authority, value) if authority else None
        if not (full and _is_published(authority, full)):
            missing.append(full or value)
    if tip:
        for value in dict.fromkeys(_SHA.findall(text or "")):
            full = _rev(authority, value)
            if (
                full
                and _is_ancestor(authority, tip, full)
                and not _is_published(authority, full)
            ):
                missing.append(full)
    dropped = [sha for sha in dropped if sha not in missing]
    if not (missing or dropped):
        return None
    return {
        "commits": list(dict.fromkeys(missing)),
        "dropped": list(dict.fromkeys(dropped)),
        "branch": branch,
        "locks": _index_locks(authority, branch, checkout),
    }


def run_baseline(data_root, project_id, task_id, workdir):
    """The card commit and checkout HEAD before a run: not commits of that run.

    Never raises: the run starts whether or not they can be read.
    """
    try:
        card = _task_card(data_root, project_id, task_id)
        checkout = workdir or card.get("worktree")
        head = _rev(checkout, "HEAD") if checkout else None
        return sorted(filter(None, {card.get("commit"), head}))
    except Exception:
        return []


def job_delivery_gap(
    data_root,
    project_id,
    task_id,
    *,
    observed,
    baseline,
    text=None,
    before_fetch=False,
    since=None,
):
    """delivery_gap for a finished run; never raises.

    before_fetch: only judge what fetch_back cannot change, that is commits
    already in the authority object store, seen from one of its own checkouts.
    With the run's start time in `since`, that checkout's reflog is read too.
    It is not read after fetch-back: an identity rewrite leaves originals there.
    """
    try:
        card = _task_card(data_root, project_id, task_id)
        checkout = observed.get("observed_cwd") or card.get("worktree")
        authority = authority_repository(data_root, project_id)
        head, commit = (
            value if value not in (baseline or ()) else None
            for value in (observed.get("observed_head"), card.get("commit"))
        )
        branch = card.get("branch") or observed.get("observed_branch")
        dropped = []
        if before_fetch:
            if not (authority and checkout):
                return None
            if _common_dir(checkout) != _common_dir(authority):
                return None
            head, commit = (
                value if value and _has_commit(authority, value) else None
                for value in (head, commit)
            )
            if since is not None:
                tip = _rev(authority, f"refs/heads/{branch}") if branch else None
                try:
                    dropped = _dropped_commits(authority, checkout, tip, since)
                except Exception:  # an extra; the card commit is still checked
                    dropped = []
        if commit and head and head.startswith(commit):
            # report_final without a commit records HEAD: judge it as a head.
            commit = None
        return delivery_gap(
            data_root,
            project_id,
            task_id,
            branch=branch,
            commits=[commit],
            heads=[head],
            dropped=dropped,
            text=text,
            checkout=checkout,
        )
    except Exception:  # informational; the run result stands
        return None


def warning_line(gap):
    """One line for the wake message; the commits lead so a cut keeps them."""
    branch = gap["branch"] or "none"
    parts = []
    if gap["commits"]:
        parts.append(
            f"COMMIT NOT BROUGHT BACK: {', '.join(gap['commits'])}"
            f" (task branch {branch})"
        )
    if gap["dropped"]:
        parts.append(
            f"Made during this run, not on the branch: {', '.join(gap['dropped'])}"
            f" (task branch {branch}; may be dropped on purpose)"
        )
    return "; ".join([*parts, *gap["locks"]])


def _delivery_lines(gap):
    branch = gap["branch"] or "(none)"
    lines = []
    if gap["commits"]:
        lines.append(
            "- COMMIT NOT BROUGHT BACK to the task branch "
            f"{branch}: {', '.join(gap['commits'])}"
        )
    if gap["dropped"]:
        lines.append(
            f"- Made during this run, not on the branch {branch} "
            f"(may be dropped on purpose): {', '.join(gap['dropped'])}"
        )
    return lines + [f"- Hint: {hint}" for hint in gap["locks"]]


def with_warning(report, gap):
    """The worker report with the delivery warning, within the 64 KiB limit."""
    if not report or not gap:
        return report
    section = ["", "## Delivery check", "", *_delivery_lines(gap), ""]
    text = report.get("text", "").rstrip("\n") + "\n" + "\n".join(section)
    content = text.encode()
    if len(content) > 65536:
        return report
    return {
        **report,
        "text": text,
        "bytes": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def fetch_back(
    data_root,
    project_id,
    task_id,
    *,
    source,
    branch=None,
    commit=None,
    text=None,
    job_id=None,
    commit_is_head=False,
):
    """Fetch reported commits into the authority repository; never raises.

    Returns a dict describing what was fetched, what refs were written and what
    failed. status is ok, partial (some commits verified, others not) or failed
    (nothing could be fetched into the authority object store). Failures are
    also journaled as worker.commits-fetch-failed. `undelivered` is set when a
    commit did not reach the task branch (see delivery_gap); commit_is_head says
    `commit` was only observed as the checkout's HEAD.
    """
    result = _fetch(
        data_root,
        project_id,
        task_id,
        source=source,
        branch=branch,
        commit=commit,
        text=text,
        job_id=job_id,
    )
    try:
        gap = delivery_gap(
            data_root,
            project_id,
            task_id,
            branch=branch or _task_card(data_root, project_id, task_id).get("branch"),
            commits=[] if commit_is_head else [commit],
            heads=[commit] if commit_is_head else [],
            text=text,
            checkout=result["source"],
        )
    except Exception as exc:  # informational; the fetch result stands
        gap = None
        result["notes"].append(f"delivery check failed: {str(exc)[:200]}")
    if gap:
        result["undelivered"] = gap
    return result


def _fetch(data_root, project_id, task_id, *, source, branch, commit, text, job_id):
    authority = authority_repository(data_root, project_id)
    result = {
        "status": "ok",
        "authority": authority,
        "source": None,
        "same_object_store": None,
        "job_ref": None,
        "branch_ref": None,
        "branch_action": None,
        "verified": [],
        "missing": [],
        "notes": [],
    }
    failures: list[str] = []

    def emit(reason):
        _emit_failure(
            data_root,
            project_id,
            task_id,
            reason=reason,
            branch=branch,
            commit=commit,
            job_id=job_id,
            authority=authority,
            source=str(source) if source else None,
        )

    if not authority:
        failures.append("the project has no registered authority repository (repository_root)")
        result["status"] = "failed"
        result["notes"] = failures
        emit(failures[0])
        return result

    source = Path(source or "").expanduser()
    result["source"] = str(source)
    if not source.is_dir():
        failures.append(f"worker checkout {source} does not exist")
        result["status"] = "failed"
        result["notes"] = failures
        emit(failures[0])
        return result

    source_common = _common_dir(source)
    authority_common = _common_dir(authority)
    if source_common is None or authority_common is None:
        failures.append("worker checkout or authority repository is not a Git working tree")
        result["status"] = "failed"
        result["notes"] = failures
        emit(failures[0])
        return result
    same_object_store = source_common == authority_common
    result["same_object_store"] = same_object_store

    branch_tip = _rev(source, f"refs/heads/{branch}") if branch else None

    candidates = []
    for value in (commit, branch_tip):
        if value and value not in candidates:
            candidates.append(value)
    for value in _SHA.findall(text or ""):
        if value not in candidates:
            candidates.append(value)
    if not candidates:
        head = _rev(source, "HEAD")
        if head:
            candidates.append(head)

    resolved = {}
    for value in candidates:
        full = _rev(source, value)
        if full and full not in resolved:
            resolved[full] = value

    primary = branch_tip or next(iter(resolved), None)
    if not primary:
        failures.append("worker checkout has no resolvable commit to fetch")
        result["status"] = "failed"
        result["notes"] = failures
        emit(failures[0])
        return result

    job_ref = f"refs/continuity/{_ref_component(task_id)}/{_ref_component(job_id)}"
    branch_ref = f"refs/heads/{branch}" if branch else None
    result["job_ref"] = job_ref
    result["branch_ref"] = branch_ref

    # 1. Bring the primary commit and its history into the authority store, and
    #    always point the job-scoped ref at it.
    if branch_tip:
        _, _, code = _git(
            authority,
            "fetch",
            "--no-tags",
            str(source),
            f"+refs/heads/{branch}:{job_ref}",
        )
        if code != 0:
            failures.append(f"could not fetch {branch} from {source} into {job_ref}")
    else:
        _, _, code = _git(
            authority, "fetch", "--no-tags", str(source), f"+{primary}:{job_ref}"
        )
        if code != 0:
            failures.append(f"could not fetch {primary} from {source} into {job_ref}")

    # 2. Fetch any additional named commits that the branch tip did not carry.
    for full in resolved:
        if not _has_commit(authority, full):
            _, _, code = _git(authority, "fetch", "--no-tags", str(source), full)
            if code != 0:
                failures.append(f"could not fetch commit {full} from {source}")

    # 3. Verify every named commit in the authority repository.
    for full in resolved:
        if _has_commit(authority, full):
            result["verified"].append(full)
        else:
            result["missing"].append(full)

    if result["missing"]:
        failures.append("missing after fetch: " + ", ".join(result["missing"]))
        result["status"] = "partial"

    # 4. Fast-forward the card branch only when that is safe.
    if branch_tip and branch_ref:
        _fast_forward(authority, source, branch, branch_ref, branch_tip, result)

    summary = []
    if failures:
        summary = failures
        if result["status"] == "ok":
            result["status"] = "failed"
        emit("; ".join(failures))
    elif not same_object_store:
        summary = [f"fetched from {source} into {job_ref}"]
    else:
        summary = ["commits already shared with the authority repository"]
    result["notes"] = summary + result["notes"]
    return result


def _fast_forward(authority, source, branch, branch_ref, tip, result):
    """Fast-forward refs/heads/<branch> to tip when safe."""
    git_dir, _, git_dir_code = _git(authority, "rev-parse", "--absolute-git-dir")
    git_dir = git_dir if git_dir_code == 0 else None
    in_progress = _in_progress(git_dir)
    if in_progress:
        result["branch_action"] = "skipped"
        result.setdefault("notes", []).append(
            "authority repository has an in-progress "
            + "/".join(in_progress)
            + f"; only {result['job_ref']} was written"
        )
        return
    checked = _checked_out_branch(authority, branch)
    if checked is True:
        result["branch_action"] = "skipped"
        result.setdefault("notes", []).append(
            f"{branch} is checked out in a worktree; left unchanged"
        )
        return
    current = _rev(authority, branch_ref)
    if current:
        if current == tip:
            result["branch_action"] = "already-at"
            result.setdefault("notes", []).append(f"{branch} already points at {tip}")
            return
        _, _, ancestor_code = _git(authority, "merge-base", "--is-ancestor", current, tip)
        if ancestor_code != 0:
            result["branch_action"] = "not-fast-forward"
            result.setdefault("notes", []).append(
                f"{branch} cannot fast-forward; left unchanged at {current}"
            )
            return
    _, _, code = _git(authority, "fetch", "--no-tags", str(source), f"{branch_ref}:{branch_ref}")
    if code == 0:
        result["branch_action"] = "fast-forwarded"
    else:
        result["branch_action"] = "skipped"
        result.setdefault("notes", []).append(
            f"{branch} could not be fast-forwarded; left unchanged"
        )


def report_section(result):
    """Markdown lines describing a fetch-back result for the worker report."""
    if not result:
        return []
    lines = ["", "## Commits fetched to authority", ""]
    if result.get("authority"):
        transport = (
            "shared object store (no fetch needed)"
            if result.get("same_object_store")
            else "fetched with git fetch"
        )
        lines.append(f"- Authority: {result['authority']} ({transport})")
    if result.get("job_ref"):
        lines.append(f"- Job ref: {result['job_ref']}")
    if result.get("branch_ref"):
        lines.append(
            f"- Card branch: {result['branch_ref']} -> {result.get('branch_action') or 'unchanged'}"
        )
    if result.get("verified"):
        lines.append("- Verified: " + ", ".join(result["verified"]))
    if result.get("undelivered"):
        lines += _delivery_lines(result["undelivered"])
    if result.get("missing"):
        lines.append("- MISSING: " + ", ".join(result["missing"]))
    for note in result.get("notes") or []:
        lines.append(f"- Note: {note}")
    return lines + [""]


def with_section(report, result):
    """Return report with the fetch section appended, or the original report.

    The report is left untouched when there is no section to add or when the
    appended content would exceed the 64 KiB report limit.
    """
    section = report_section(result)
    if not report or not section:
        return report
    content = report.get("text", "").rstrip("\n") + "\n" + "\n".join(section)
    if len(content.encode()) > 65536:
        return report
    return {**report, "text": content, "bytes": len(content.encode())}


def worker_checkout(data_root, project_id, task_id, cwd=None):
    """The checkout a worker's report describes.

    The process directory when it is inside a Git working tree; otherwise the
    card's recorded worktree. Adapters started through a wrapper script run
    their MCP server from the wrapper's directory (often a scratch directory
    such as /var/tmp), which says nothing about the work.
    """
    import subprocess

    from .collaboration_registry import default_data_root, load_task_record

    here = cwd or os.getcwd()

    def inside(path):
        try:
            return subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--is-inside-work-tree"],
                capture_output=True, text=True, timeout=10, check=False,
            ).stdout.strip() == "true"
        except (OSError, subprocess.SubprocessError):
            return False

    if inside(here) or not (project_id and task_id):
        return here
    try:
        record = load_task_record(
            Path(data_root or default_data_root()),
            project_id=project_id,
            task_id=task_id,
        )
    except (OSError, ValueError):
        return here
    task = (record or {}).get("task")
    worktree = (task or {}).get("worktree")
    if worktree and Path(worktree).is_dir() and inside(worktree):
        return str(worktree)
    return here

