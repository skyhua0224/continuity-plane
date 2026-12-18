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

import os
import re
import subprocess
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
):
    """Fetch reported commits into the authority repository; never raises.

    Returns a dict describing what was fetched, what refs were written and what
    failed. status is ok, partial (some commits verified, others not) or failed
    (nothing could be fetched into the authority object store). Failures are
    also journaled as worker.commits-fetch-failed.
    """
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

