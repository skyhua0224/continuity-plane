"""Verification the dispatcher runs itself after a job (verification_gate VI-3, VI-5, VI-6).

A worker's own report is declared evidence. What satisfies the completion gate
is a record with authority ``dispatcher-observed``: commands the dispatcher ran
in the worker checkout, at the commit the fetch-back verified, after the job
ended. Both the post-processing hook and a controller's explicit rerun use
this module to run the commands and store that record.

The same module holds the VI-5 dispatch guard: after three dispatcher
verifications that failed at three different commits, the card goes back to a
person (``--force --force-reason`` records the decision to continue anyway).

One job's commands run at a time per user and host, so that several full suites
do not pile up. A job that has to wait shows ``queued``, and once it has its turn
looks again: an earlier pass of the commit is reused, and the run is skipped when
the commit is no longer under review or its checkout has been edited since.

Ordering: the job's terminal event is journaled before this runs, so the
controller wakes while verification may still be in flight. The job document
carries a ``running`` marker for that window; ``worker report`` and ``task show``
print ``verification: running/<summary>`` from it, and ``worker.verification-
recorded`` is journaled when the record is stored.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock; suites do not queue
    fcntl = None

from . import diagnostics
from . import verification_gate
from .collaboration_registry import (
    CollaborationRegistryError,
    _atomic_write,
    _load_ledger,
    _locked,
    _now,
    default_data_root,
    load_ledger_outline,
    load_task_record,
    record_dispatcher_verification,
)
from .execution_outbox import change as journal
from .supervisor import process_state

VERIFY_FAILURES_GATE = "verify_failures"
FAILING_COMMITS = 3
MAX_OUTPUT_TAIL = 2048
RECORD_LIMIT = 32768
DIRTY_PATHS_LIMIT = 10
CLOSING_LOCK = "closing-suite.lock"
LOCK_POLL_SECONDS = 1.0
TURN_STALL_SECONDS = verification_gate.MAX_TIMEOUT_SECONDS + 600
STOPPED = "stopped by the controller, not verified"
HELD = "not verified: the turn is held by "
UNKNOWN = "changes unknown: execution host fetch-back failed: "
LOCK_HOLDER_BYTES = 1024
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
# A verify command sees the checkout, not the dispatcher's session: controller
# variables, credential names and git location overrides never reach it. The two
# test-slot settings describe the host, so a test runner does see them.
_HOST_ENV_KEYS = frozenset({"CONTINUITY_TEST_SLOTS", "CONTINUITY_TEST_SLOT_DIR"})
_CREDENTIAL = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL", re.I
)
_GIT_ENV_KEYS = frozenset(
    {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR"}
)


# ---------------------------------------------------------------- --verify


def parse_verify(values):
    """`--verify NAME=COMMAND` rows (repeatable) as policy-shaped verify entries."""
    commands = []
    for value in values or ():
        name, separator, command = str(value).partition("=")
        if not separator or not _NAME.fullmatch(name):
            raise ValueError(
                "--verify must be NAME=COMMAND with NAME matching "
                f"{_NAME.pattern} (lowercase letters, digits, '.', '_' or '-'): {value!r}"
            )
        command = command.strip()
        if not command or len(command) > 2048:
            raise ValueError(f"--verify {name}: the command must be 1–2048 characters")
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            raise ValueError(f"--verify {name}: the command does not split into argv: {exc}") from exc
        if not argv:
            raise ValueError(f"--verify {name}: the command is empty")
        if any(row["name"] == name for row in commands):
            raise ValueError(f"--verify {name}: the name is given twice")
        commands.append(
            {
                "name": name,
                "command": command,
                "timeout_seconds": verification_gate.DEFAULT_TIMEOUT_SECONDS,
                "required": True,
            }
        )
    if len(commands) > verification_gate.MAX_VERIFY:
        raise ValueError(f"at most {verification_gate.MAX_VERIFY} --verify commands")
    return commands


def commands_for(data_root, project_id, job):
    """(commands, source): the job's recorded --verify list, else the policy's."""
    recorded = job.get("verify") if isinstance(job, dict) else None
    if isinstance(recorded, list) and recorded:
        return recorded, {"origin": "job"}
    policy = verification_gate.load_policy(data_root or default_data_root(), project_id)
    source = policy.get("source") or {}
    return policy["verify"], {
        "origin": "policy",
        "ref": source.get("ref"),
        "commit": source.get("commit"),
    }


def registered_checks_for(data_root, project_id):
    policy = verification_gate.load_policy(data_root or default_data_root(), project_id)
    source = policy.get("source") or {}
    return policy.get("check", []), {
        "origin": "policy",
        "root": source.get("root"),
        "ref": source.get("ref"),
        "commit": source.get("commit"),
    }


# ---------------------------------------------------------------- after a job


def _env():
    return diagnostics.without_installed_package({
        key: value
        for key, value in os.environ.items()
        if (key in _HOST_ENV_KEYS or not key.startswith("CONTINUITY_"))
        and not _CREDENTIAL.search(key)
        and key not in _GIT_ENV_KEYS
    })


def _git(checkout, *args):
    try:
        done = subprocess.run(
            ["git", "-C", str(checkout), *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def _short(sha):
    return (sha or "")[:12]


def _dirty(checkout):
    """(dirty, first paths) from `git status --porcelain` in the checkout."""
    text = _git(checkout, "status", "--porcelain", "--untracked-files=all")
    if text is None:
        return None, []
    paths = [line[3:].strip() for line in text.splitlines() if line.strip()]
    return bool(paths), paths[:DIRTY_PATHS_LIMIT]


def closing_sentence(reason):
    if reason == "nothing changed":
        return {"zh": "工作区没有变化，已跳过验证。", "en": "Verification skipped, nothing changed."}
    if reason == STOPPED:
        return {"zh": "主控已停止验证，结果未核实。", "en": "Stopped by the controller, not verified."}
    if isinstance(reason, str) and reason.startswith(UNKNOWN):
        detail = reason[len(UNKNOWN):]
        return {"zh": f"改动情况未知：执行主机结果未取回（{detail}），本地结果不代表主机上的改动。",
                "en": f"Changes unknown: execution host fetch-back failed ({detail}); "
                      "local results do not cover the host's changes."}
    if isinstance(reason, str) and reason.startswith(HELD):
        holder = reason[len(HELD):]
        if not re.fullmatch(r"job-[a-zA-Z0-9_-]{1,80}", holder):
            holder = None
        return {"zh": f"未验证：{holder or '未知任务'} 仍占用验证轮次。",
                "en": f"Not verified: the turn is held by {holder or 'an unknown job'}."}


def _forget_stop(job):
    """Drop a stop request no run ever answered; one written from now on stays."""
    with contextlib.suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
        path = Path(job["job_dir"]) / "job.json"
        with _locked(path):
            current = json.loads(path.read_text(encoding="utf-8"))
            if (current.get("verification") or {}).pop("stop_requested", None):
                _atomic_write(path, current)


def _mark(job, **state):
    """Persist the verification state on the job document for `worker report`."""
    try:
        path = Path(job["job_dir"]) / "job.json"
        with _locked(path):
            current = json.loads(path.read_text(encoding="utf-8"))
            if (current.get("verification") or {}).get("stop_requested"):
                if state["status"] not in {"not-verified", "stopped"}:
                    raise _NotVerified(STOPPED)
                state.update(status="stopped", reason=STOPPED)
            current["verification"] = {**state, "at": _now(), "rerun": bool(job.get("rerun"))}
            _atomic_write(path, current)
        sentence = closing_sentence(state.get("reason"))
        if path.parent.parent.name == "worker-jobs" and (sentence or job.get("rerun")):
            from .worker_dispatch import _update_indexed_job

            _update_indexed_job(path.parents[2] / "worker-jobs.json", job["task_id"], job["job_id"],
                                {"closing": sentence, "closing_at": current["verification"]["at"]})
    except (OSError, ValueError, KeyError, TypeError):
        pass  # the marker is for the report; the record itself is the evidence


def run_check(spec, checkout, stopped=None):
    """Run one verify command without a shell; return its evidence row."""
    limit = int(spec.get("timeout_seconds") or verification_gate.DEFAULT_TIMEOUT_SECONDS)
    code, output, elapsed, problem = diagnostics._run_process(
        {**spec, "timeout_seconds": limit}, checkout, env=_env(), stopped=stopped,
    )
    status = "pass" if code == 0 else "fail"
    if problem:
        status = "not-run" if problem.startswith("not run:") else "fail"
        if problem.startswith("timeout"):
            problem = f"timeout in {elapsed:.2f}s (limit {limit}s; process group killed)"
    return {"name": spec["name"], "command": spec["command"], "required": bool(spec.get("required", True)),
            "timeout_seconds": limit, "output_tail": output, "status": status,
            "result": problem or f"{code} in {elapsed:.2f}s"}


def _summary(checks):
    return {
        "passed": sum(1 for c in checks if c["status"] == "pass"),
        "failed": sum(1 for c in checks if c["status"] == "fail"),
        "not_run": sum(1 for c in checks if c["status"] == "not-run"),
        "required_failed": [
            c["name"] for c in checks if c["required"] and c["status"] != "pass"
        ],
    }


def _fit(record):
    """Shorten the record until it fits the ledger's size limit.

    The list of changed files goes first (nothing reads it back), then findings,
    then output. Every pass removes something or the loop ends: the caller holds
    the host-wide verification turn, so it must never spin.
    """
    while len(json.dumps(record, ensure_ascii=False).encode()) > RECORD_LIMIT:
        files = record.get("diagnostics_changed_files")
        if files:
            record.setdefault("diagnostics_changed_files_total", len(files))
            record["diagnostics_changed_files"] = files[: len(files) // 2]
            continue
        if record.get("diagnostics"):
            values = record["diagnostics"]
            if len(values) > 1:
                del values[len(values) // 2 :]
                continue
            message = values[0].get("message", "")
            if len(message) > 1:
                values[0]["message"] = message[: len(message) // 2]
                continue
        longest = max(record["checks"], key=lambda c: len(c["output_tail"].encode()))
        tail = longest["output_tail"].encode()
        if not tail:
            break
        longest["output_tail"] = tail[: len(tail) // 2].decode("utf-8", "ignore")
    return record


def _skipped(job, data, project_id, task_id, reason, count):
    outcome = {"status": "skipped", "reason": reason, "commands": count}
    _mark(job, status="skipped", reason=reason)
    try:
        journal(
            data, project_id, "worker.verification-skipped", task_id,
            job_id=job.get("job_id"), reason=reason, commands=count,
        )
    except (OSError, ValueError, KeyError):
        pass
    return _submission_gate_result(outcome, data, project_id, task_id)


def _submission_gate_result(outcome, data, project_id, task_id):
    if verification_gate.review_submission_gate_mode(data, project_id) == "off":
        return outcome
    try:
        outcome["submission_gate"] = verification_gate.finalize_review_submission(
            data, project_id, task_id
        )
    except Exception as exc:
        outcome["submission_gate"] = {"state": "held", "reason": str(exc)[:300]}
    return outcome


def _covers(record, tip, commands, registered, diagnostic_source):
    """True when this record is a clean, complete pass of exactly these checks at `tip`."""

    def row(name, command, required, limit):
        limit = int(limit or verification_gate.DEFAULT_TIMEOUT_SECONDS)
        return (name, command, bool(required), limit)

    wanted = [
        row(spec["name"], spec["command"], spec.get("required", True), spec.get("timeout_seconds"))
        for spec in commands
    ] + [
        row(
            f"check:{spec['id']}", spec["command"],
            spec.get("severity", "error") == "error", spec.get("timeout_seconds"),
        )
        for spec in registered
    ]
    return (
        record.get("authority") == verification_gate.DISPATCHER_AUTHORITY
        and record.get("commit") == tip
        and record.get("dirty") is False
        and all(check.get("status") == "pass" for check in record["checks"])
        and sorted(
            row(c["name"], c["command"], c["required"], c.get("timeout_seconds"))
            for c in record["checks"]
        )
        == sorted(wanted)
        # Registered checks compare with the policy's commit.
        and (not registered or record.get("diagnostics_policy") == diagnostic_source)
    )


def _earlier_pass(data, project_id, tip, *checks):
    """(card, record) of a clean, passing run of the same commands at this commit.

    A review, or a job that changed nothing, ends at a commit the dispatcher
    has often verified already; running the whole suite again tells nothing new.
    Failed runs are never reused, nor runs under another time limit. Like every
    record this one speaks for the commit: files Git ignores are not compared.
    """

    def usable(details):
        for record in reversed(details.get("verification_records") or []):
            if not record.get("reused_from") and _covers(record, tip, *checks):
                return record
        return None

    details = load_ledger_outline(data, project_id, detail=usable)["task_details"]
    found = [(card, record) for card, record in details.items() if record]
    return max(found, key=lambda row: row[1].get("recorded_at") or "", default=(None, None))


class _NotVerified(Exception):
    pass


def _lock_holder(fd):
    """What the holder wrote into the lock file; empty while it is writing."""
    try:
        value = json.loads(os.pread(fd, LOCK_HOLDER_BYTES, 0))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


@contextlib.contextmanager
def _closing_turn(data, holder, waiting, *, sleep=time.sleep, stopped=None):
    """Wait until no other job of this user is running its commands on this host.

    An flock on a file in the data root, which the kernel drops when the holding
    process dies; verify commands do not inherit it. ``waiting(other)`` is called
    for each holder waited on. Without flock, or a lock file, nothing queues.
    """
    fd = None

    def unlocked(why):
        with contextlib.suppress(OSError, ValueError):  # a closed stderr must not stop the run
            print(
                f"continuity: cannot lock {Path(data) / CLOSING_LOCK} ({why}); "
                "verify commands run without queueing",
                file=sys.stderr, flush=True,
            )

    if fcntl is None:
        unlocked("this platform has no flock")
    else:
        try:
            fd = os.open(Path(data) / CLOSING_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            unlocked(exc.strerror or exc)
    if fd is None:
        yield
        return
    try:
        told = None
        observations = 0
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if stopped and stopped():
                    raise _NotVerified(STOPPED)
                other = _lock_holder(fd)
                if told is None or (other and other != told):
                    since = time.monotonic()
                    observations = 0
                    waiting(other)
                    told = other
                observations += 1
                if observations >= 3 and time.monotonic() - since >= TURN_STALL_SECONDS:
                    raise _NotVerified(HELD + str(told.get("job_id") or "an unknown job"))
                sleep(LOCK_POLL_SECONDS)
                continue
            except OSError as exc:  # this file system cannot lock
                unlocked(exc.strerror or exc)
                yield
                return
            break

        def progress(step):
            with contextlib.suppress(OSError):
                os.pwrite(fd, json.dumps({**holder, "step": step}).encode().ljust(LOCK_HOLDER_BYTES), 0)

        progress(0)
        yield progress
    finally:
        os.close(fd)


def _card(data, project_id, task_id):
    try:
        record = load_task_record(data, project_id=project_id, task_id=task_id)
    except (OSError, ValueError, KeyError):
        return {}
    return record["task"] if record else {}


def _commit(checkout, name):
    """The full SHA of a commit the checkout's repository knows, else None."""
    if not name:
        return None
    found = _git(checkout, "rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}")
    return found.strip() if found else None


def _contains(checkout, ancestor, commit):
    return _git(checkout, "merge-base", "--is-ancestor", ancestor, commit) is not None


def _commit_times(checkout, *revisions):
    return [int(t) for t in (_git(checkout, "log", "--format=%ct", *revisions) or "").split()]


def _superseded(checkout, tip, card, status_at_start):
    """Why `tip` is no longer the commit under review, or None.

    A card may still report an earlier round's commit; only a later one, built
    on `tip` or committed after it, means the review has moved on.
    """
    if _commit(checkout, "HEAD") != tip:
        return f"the worker checkout moved on from {_short(tip)}"
    if card.get("status") == "queued" and status_at_start != "queued":
        return "the card was sent back to queued"
    branch = card.get("branch")
    head = _commit(checkout, f"refs/heads/{branch}") if branch else None
    if head and head != tip and _contains(checkout, tip, head):
        return f"the card's branch {branch} moved on to {_short(head)}"
    reported = _commit(checkout, card.get("commit"))
    if not reported or reported == tip or _contains(checkout, reported, tip):
        return None
    if _contains(checkout, tip, reported) or (
        _commit_times(checkout, "-1", reported) > _commit_times(checkout, "-1", tip)
    ):
        return f"the card now reports commit {_short(reported)}, not {_short(tip)}"
    return None


def checkout_state(checkout):
    # Plumbing that creates commits without updating this worktree's HEAD reflog is invisible.
    log = _git(checkout, "reflog", "show", "--format=%H", "HEAD")
    return {
        "path": str(Path(checkout).resolve()),
        "head": _commit(checkout, "HEAD"),
        "reflog": len(log.splitlines()) if log else None,
        "status": _git(checkout, "status", "--porcelain", "--untracked-files=all"),
    }


def after_job(job, result, fetch):
    """Run the verify commands for a finished job and record what the dispatcher saw.

    Never raises: the job result stands, and each outcome is reported in the
    returned dict (``none``, ``skipped``, ``pass``/``fail`` or ``error``).
    """
    _forget_stop(job)
    data = Path(job.get("data_root") or default_data_root())
    project_id, task_id = job["project_id"], job["task_id"]
    sync = result.get("execution_host_sync")
    unknown = None
    if sync and sync.get("status") != "ok":
        unknown = UNKNOWN + ("; ".join(sync.get("notes") or []) or str(sync.get("status")))[:300]
    # Per-run facts travel with the job: `ran` collects the rows a stop must keep.
    job = {**job, "ran": [], "unknown_changes": unknown}
    try:
        commands, source = commands_for(data, project_id, job)
        registered, diagnostic_source = registered_checks_for(data, project_id)
    except Exception as exc:  # informational; the job result stands
        return _submission_gate_result(
            {"status": "error", "reason": str(exc)[:300]}, data, project_id, task_id
        )
    if not commands and not registered:
        if job.get("rerun"):
            _mark(job, status="none", commit=fetch["verified"][0])
        return _submission_gate_result(
            {"status": "none", **({"reason": unknown} if unknown else {})}, data, project_id, task_id
        )
    # Never fall back to the dispatcher's own working directory.
    location = result.get("observed_cwd") or job.get("worktree")
    checkout = Path(location) if isinstance(location, str) and location.strip() else None
    present = checkout is not None and checkout.is_dir()
    tip = _git(checkout, "rev-parse", "--verify", "HEAD^{commit}") if present else None
    tip = tip.strip() if tip else None
    verified = fetch.get("verified") if isinstance(fetch, dict) else None
    reason = None
    if tip is None:
        reason = (
            "the worker checkout has no HEAD" if present
            else "the worker checkout is gone"
        )
    elif not isinstance(verified, list) or tip not in verified:
        reason = f"checkout HEAD {_short(tip)} is not a commit the fetch-back verified"
    if reason:
        return _skipped(job, data, project_id, task_id, reason, len(commands))
    try:
        return _verify(job, data, project_id, task_id, checkout, tip, fetch,
                       commands, source, registered, diagnostic_source)
    except _NotVerified as exc:
        from .collaboration_inbox import send_message
        from .controller_lease import active_owner

        reason = str(exc)
        outcome = {"status": "not-verified", "reason": reason, "commit": tip}
        failures, seen = [], {}
        if reason == STOPPED:
            failures = [c for c in job["ran"] if c["status"] == "fail"][:63]
            names = [c["name"] for c in failures if c["required"]]
            outcome.update(status="stopped", failed=len(failures), required_failed=names)
            if failures:
                # With the tree state, these failures also outrank an older pass elsewhere.
                dirty, paths = _dirty(checkout)
                seen = {"dirty": dirty, "dirty_paths": paths}
        with contextlib.suppress(OSError, ValueError):
            send_message(data, project_id=project_id, task_id=task_id, sender="dispatcher",
                         recipient=active_owner(data, project_id) or job.get("controller") or "controller",
                         body=f"{task_id}: {reason}" + _seen_failures(outcome))
        record_dispatcher_verification(data, project_id, task_id, _fit({
            "actor": "dispatcher", "commit": tip, "job_id": job.get("job_id"),
            "checks": [{"name": "closing", "command": "verification", "required": True,
                        "status": "not-run", "result": reason, "output_tail": ""}, *failures],
            "unverified": [text for text in (reason, unknown) if text], **seen,
        }))
        _mark(job, **outcome)
        return _submission_gate_result(outcome, data, project_id, task_id)


def _seen_failures(outcome):
    names = outcome.get("required_failed")
    return f"; failed before the stop: {', '.join(names)}" if names else ""


def _passed_at(data, project_id, task_id, tip, *checks):
    """True when the card's latest dispatcher record of `tip` passed these checks, nothing unknown."""
    try:
        record = load_task_record(data, project_id=project_id, task_id=task_id)
    except (OSError, ValueError, KeyError):
        return False
    for row in reversed((record or {}).get("details", {}).get("verification_records") or []):
        if row.get("authority") == verification_gate.DISPATCHER_AUTHORITY and row.get("commit") == tip:
            return not row.get("unverified") and _covers(row, tip, *checks)
    return False


def _verify(job, data, project_id, task_id, checkout, tip, fetch,
            commands, source, registered, diagnostic_source):
    status_at_start = (job.get("round_start") or {}).get("card_status") or _card(
        data, project_id, task_id
    ).get("status")

    start = job.get("checkout_start") or {}
    unknown = job.get("unknown_changes")
    if (not job.get("rerun") and not unknown
            and start.get("head") == tip and start.get("reflog") and start.get("status") == ""
            and start == checkout_state(checkout)
            and _passed_at(data, project_id, task_id, tip, commands, registered, diagnostic_source)):
        return _skipped(job, data, project_id, task_id, "nothing changed", len(commands))

    def without_running(dirty):
        """The outcome when these commands need not run, else None."""
        if job.get("rerun"):
            if dirty is not False or _commit(checkout, "HEAD") != tip:
                raise _NotVerified("not verified: the worktree changed while waiting")
            return None
        if dirty is False and source["origin"] != "job" and not unknown:
            card, earlier = _earlier_pass(
                data, project_id, tip, commands, registered, diagnostic_source
            )
            if earlier:
                _mark(job, status="recording", commit=tip)
                try:
                    stored = record_dispatcher_verification(
                        data,
                        project_id,
                        task_id,
                        {
                            **earlier,
                            "reused_from": {
                                "task_id": card,
                                "job_id": earlier.get("job_id"),
                                "recorded_at": earlier.get("recorded_at"),
                            },
                        },
                    )
                except (OSError, ValueError, KeyError):
                    pass  # run the commands instead
                else:
                    return _finished(job, data, project_id, task_id, stored, source)
        reason = _superseded(checkout, tip, _card(data, project_id, task_id), status_at_start)
        if reason:
            return _skipped(job, data, project_id, task_id, reason, len(commands))
        return None

    def stopped():
        try:
            current = json.loads((Path(job["job_dir"]) / "job.json").read_text())
            return (current.get("verification") or {}).get("stop_requested")
        except (OSError, KeyError, ValueError):
            return False

    dirty_at_end = _dirty(checkout)[0]
    outcome = without_running(dirty_at_end)
    if outcome:
        return outcome
    turn = contextlib.nullcontext()
    if commands:
        turn = _closing_turn(
            data,
            {"job_id": job.get("job_id"), "task_id": task_id, "project_id": project_id},
            lambda other: _mark(
                job, status="queued", commit=tip, commands=len(commands), waiting_for=other
            ),
            stopped=stopped,
        )
    # The record is stored before the turn ends, so the next job can reuse it.
    with turn as progress:
        # While this job waited, the commit may have been verified or left behind.
        dirty, dirty_paths = _dirty(checkout)
        outcome = without_running(dirty)
        if outcome:
            return outcome
        if dirty_at_end is False and dirty:
            # Someone else is working there now; a run would not test the commit.
            reason = f"the worker checkout was edited after the job ended at {_short(tip)}"
            return _skipped(job, data, project_id, task_id, reason, len(commands))
        return _run_and_record(
            job, data, project_id, task_id, checkout, tip, dirty, dirty_paths,
            fetch, commands, source, registered, diagnostic_source, progress, stopped,
        )


def _registered_row(row, registered):
    """A registered check's result as a row of the verification record."""
    spec = next(spec for spec in registered if spec["id"] == row["id"])
    return {
        "name": f"check:{row['id']}",
        "command": row["command"],
        "required": spec.get("severity", "error") == "error",
        "timeout_seconds": spec.get("timeout_seconds", verification_gate.DEFAULT_TIMEOUT_SECONDS),
        "output_tail": row.get("output_tail", ""),
        "status": row["status"] if row["status"] in {"fail", "not-run"} else "pass",
        "result": (
            f"{row['status']} in {row['seconds']:.3f}s"
            + (f": {diagnostics.render_summary(row['diagnostics'])}" if row["diagnostics"] else "")
        ),
    }


def _run_and_record(
    job, data, project_id, task_id, checkout, tip, dirty, dirty_paths,
    fetch, commands, source, registered, diagnostic_source, progress, stopped,
):
    _mark(job, status="running", commit=tip, commands=len(commands))

    def guard():
        if stopped():
            raise _NotVerified(STOPPED)
        if job.get("rerun") and (_commit(checkout, "HEAD") != tip or _dirty(checkout)[0] is not False):
            raise _NotVerified("not verified: the worktree changed during verification")

    checks = job["ran"]
    for step, spec in enumerate(commands, 1):
        if progress:
            progress(step)
        guard()
        checks.append(run_check(spec, checkout, stopped=stopped))
        guard()
    if progress:
        progress(len(commands) + 1)
    partial = []
    try:
        diagnostic_result = diagnostics.run_checks(
            registered, checkout, guard=guard, stopped=stopped, on_result=partial.append,
            changed=diagnostics.changed_files(
                checkout,
                diagnostic_source.get("root"),
                diagnostic_source.get("ref", "refs/heads/main"),
            ),
        )
    except _NotVerified:
        checks.extend(_registered_row(row, registered) for row in partial)
        raise
    if not commands and not diagnostic_result["checks"]:
        _mark(job, status="none", commit=tip)
        return _submission_gate_result({"status": "none"}, data, project_id, task_id)
    checks.extend(_registered_row(row, registered) for row in diagnostic_result["checks"])
    checks = checks[:64]
    trusted_policy = verification_gate.load_policy(data, project_id)
    required_ids, definition_digest = verification_gate._policy_check_contract(trusted_policy)
    record = _fit(
        {
            "commit": tip,
            "actor": "dispatcher",
            "job_id": job.get("job_id"),
            "checks": checks,
            "unverified": [
                f"{c['name']}: {c['result']}" for c in checks if c["status"] == "not-run"
            ] + ([job["unknown_changes"]] if job.get("unknown_changes") else []),
            "dirty": dirty,
            "dirty_paths": dirty_paths,
            "policy": {
                **(trusted_policy.get("source") or {}),
                "origin": source.get("origin"),
                "required_check_ids": required_ids,
                "check_definition_sha256": definition_digest,
            },
            "diagnostics": diagnostic_result["diagnostics"],
            "diagnostics_counts": diagnostic_result["counts"],
            "diagnostics_policy": diagnostic_source,
            "diagnostics_changed_files": diagnostic_result["changed_files"],
            "fetch_status": fetch.get("status") if isinstance(fetch, dict) else None,
        }
    )
    summary = _summary(checks)
    _mark(job, status="recording", commit=tip)
    try:
        stored = record_dispatcher_verification(data, project_id, task_id, record)
    except Exception as exc:
        reason = str(exc)[:300]
        _mark(job, status="error", commit=tip, reason=reason)
        return _submission_gate_result(
            {"status": "error", "commit": tip, "reason": reason, **summary},
            data, project_id, task_id,
        )
    outcome = _finished(job, data, project_id, task_id, stored, source)
    if diagnostic_result["checks"]:
        try:
            ledger = _load_ledger(data, project_id)
            task_record = next(
                (item for item in ledger.get("tasks", []) if item.get("task_id") == task_id),
                {},
            )
            diagnostics.record_event(
                data,
                project_id,
                task_id,
                diagnostic_result,
                assignee=job.get("assignee") or task_record.get("assignee"),
                model=job.get("model"),
                job_id=job.get("job_id"),
            )
        except (OSError, ValueError, KeyError):
            pass
    return outcome


def _finished(job, data, project_id, task_id, record, source):
    """Show a stored record on the job and in the journal; returns the outcome."""
    summary = _summary(record["checks"])
    reused = {"reused_from": record["reused_from"]} if record.get("reused_from") else {}
    unknown = {"reason": job["unknown_changes"]} if job.get("unknown_changes") else {}
    outcome = {
        **summary,
        "status": "pass" if not summary["required_failed"] else "fail",
        "commit": record["commit"],
        "dirty": record.get("dirty"),
        "commands": len(record["checks"]),
        "source": source["origin"],
        "recorded_at": record.get("recorded_at"),
        "diagnostics": record.get("diagnostics"),
        "diagnostics_counts": record.get("diagnostics_counts"),
        **reused,
        **unknown,
    }
    _mark(
        job, status=outcome["status"], commit=outcome["commit"],
        passed=summary["passed"], failed=summary["failed"], **reused, **unknown,
    )
    evidence_ref = (
        f"dispatcher-verification://{task_id}/{record.get('job_id') or job.get('job_id') or 'unknown'}"
        f"/{record.get('commit')}"
    )
    try:
        journal(
            data, project_id, "worker.verification-recorded", task_id,
            event_id=(
                f"verification:{task_id}:{record.get('job_id') or job.get('job_id') or 'unknown'}"
                f":{record.get('commit')}"
            ),
            job_id=job.get("job_id"), outcome=outcome["status"], commit=outcome["commit"],
            passed=summary["passed"], failed=summary["failed"],
            not_run=summary["not_run"], required_failed=summary["required_failed"],
            dirty=outcome["dirty"], source=source["origin"], **reused,
            evidence_ref=evidence_ref,
        )
    except (OSError, ValueError, KeyError):
        pass
    return _submission_gate_result(outcome, data, project_id, task_id)


# ---------------------------------------------------------------- VI-5


def _required_failures(record):
    return [
        c["name"]
        for c in record.get("checks") or []
        if isinstance(c, dict) and c.get("required") and c.get("status") != "pass"
    ]


def _interrupted(record):
    """A stopped or held run that saw no failure: unverified, but not a failure."""
    checks = record.get("checks") or []
    return not any(c.get("status") == "fail" for c in checks) and any(
        c.get("name") == "closing"
        and (c.get("result") == STOPPED or str(c.get("result")).startswith(HELD))
        for c in checks
    )


def failing_commits(details):
    """The last FAILING_COMMITS dispatcher records when each failed at its own commit.

    Stopped and held runs without a failure are left out: they are neither.
    """
    observed = [
        r
        for r in (details or {}).get("verification_records") or []
        if isinstance(r, dict)
        and r.get("authority") == verification_gate.DISPATCHER_AUTHORITY
        and not _interrupted(r)
    ]
    latest = observed[-FAILING_COMMITS:]
    if len(latest) < FAILING_COMMITS or not all(_required_failures(r) for r in latest):
        return []
    commits = [r.get("commit") for r in latest]
    return latest if len(set(commits)) == FAILING_COMMITS else []


def _basis(record):
    return {
        "job_id": record.get("job_id"),
        "commit": record.get("commit"),
        "recorded_at": record.get("recorded_at"),
        "failed": _required_failures(record),
    }


def _verify_failures_refusal(task, project_id, records, *, data, apart=0):
    """Refuse the dispatch with the rule, its basis and the ways forward."""
    lines = [
        f"cannot dispatch card {task['task_id']}: its last {len(records)} dispatcher-run "
        "verifications failed at different commits, so the verify-failures gate "
        "returns the card to a person instead of starting another attempt under "
        "the same checks.",
        f"Stopped or held runs without a failure are counted apart, not here: {apart}.",
        "Basis (oldest first):",
    ]
    for record in records:
        lines.append(
            f"  job {record.get('job_id') or '?'} at {_short(record.get('commit'))}: "
            "failed " + (", ".join(_required_failures(record)) or "no required check")
        )
    try:
        profiles = json.loads((Path(data) / "executor-adapters.json").read_text())
    except (OSError, ValueError):
        profiles = {}
    models = ", ".join(sorted(profiles)) or "none configured"
    scope = f"--project-id {project_id} --task-id {task['task_id']}"
    lines += [
        "Review the failures, fix the cause or change the checks on the integration "
        "ref, then continue with a recorded reason, or hand the card to another "
        "model; no worker started:",
        f"  continuity worker resume {scope} --force --force-reason '<why this attempt differs>'",
        f"  continuity worker dispatch {scope} --model MODEL --fresh --force --force-reason '<why starting over differs>'",
        f"  continuity worker handoff {scope} --to-model MODEL --continuation '<what to do differently>'  (configured: {models})",
        "A forced dispatch records its reason in the change feed.",
    ]
    raise CollaborationRegistryError(
        "\n".join(lines),
        failed_gate=VERIFY_FAILURES_GATE,
        reason="three-failing-commits",
        records=[_basis(r) for r in records],
        threshold=FAILING_COMMITS,
        mode="enforce",
        handoff_command=(
            f"continuity worker handoff {scope} --to-model MODEL"
        ),
        resume_command=(
            f"continuity worker resume {scope} --force --force-reason REASON"
        ),
        configured_models=sorted(profiles),
    )


def require_commit_progress(
    data,
    project_id,
    task,
    *,
    force=False,
    force_reason=None,
    dry_run=False,
    ledger=None,
):
    """VI-5: after three dispatcher verifications failing at three commits, a person decides.

    ``enforce`` refuses the dispatch (failed_gate=verify_failures); ``observe``
    lets it start and records a warning; ``off`` does not look. ``--force
    --force-reason`` passes in enforce and is recorded. Returns None when the
    card has no such run of failures, else the assessment for the dispatch plan.
    """
    data = Path(data)
    if force and (not isinstance(force_reason, str) or not force_reason.strip()):
        raise CollaborationRegistryError(
            "--force requires a recorded --force-reason",
            failed_gate=VERIFY_FAILURES_GATE,
            reason="force-reason-missing",
        )
    if ledger is None:
        try:
            ledger = _load_ledger(data, project_id)
        except (OSError, ValueError, KeyError):
            ledger = {}
    details = (ledger.get("task_details") or {}).get(task["task_id"]) or {}
    records = failing_commits(details)
    if not records:
        return None
    mode = verification_gate.gate_mode(data, project_id)
    assessment = {
        "mode": mode,
        "threshold": FAILING_COMMITS,
        "records": [_basis(r) for r in records],
        "stopped_or_held": sum(map(_interrupted, details.get("verification_records") or [])),
    }
    if mode == "off":
        return assessment
    if not force:
        if not dry_run:
            journal(
                data,
                project_id,
                "dispatch.verify-failures-refused"
                if mode == "enforce"
                else "dispatch.verify-failures-warning",
                task["task_id"],
                gate=VERIFY_FAILURES_GATE,
                records=assessment["records"],
            )
        if mode == "enforce":
            _verify_failures_refusal(
                task, project_id, records, data=data, apart=assessment["stopped_or_held"]
            )
        assessment["warning"] = (
            f"the last {len(records)} dispatcher-run verifications failed at "
            "different commits; this attempt starts because the gate is in observe mode"
        )
        return assessment
    if not dry_run:
        journal(
            data,
            project_id,
            "dispatch.verify-failures-forced",
            task["task_id"],
            gate=VERIFY_FAILURES_GATE,
            force_reason=force_reason.strip(),
            records=assessment["records"],
        )
    return {**assessment, "forced": True, "force_reason": force_reason.strip()}


# ---------------------------------------------------------------- the stamp


def runner_gone(document):
    """True when the process that would run a job's verify commands has died."""
    return process_state(
        document.get("runner_pid"),
        document.get("runner_identity"),
        document.get("runner_host"),
    ) == "gone"


def report_state(data_root, project_id, task_id):
    """The verification stamp for `worker report` and `task show`.

    ``state`` is ``queued`` while the job waits its turn and ``running`` while the
    dispatcher's commands are in flight (the job document's marker), else who
    verified the card's commit: ``dispatcher``, ``executor`` or ``none``. A worker
    that never reported a commit is stamped at the tip the dispatcher verified.
    ``summary`` is the one-line answer of VI-6.
    """
    from .worker_dispatch import _indexed_job
    from .collaboration_registry import load_task_record

    data = Path(data_root or default_data_root())
    marker = document = None
    job = _indexed_job(data, project_id, task_id)
    if job and job.get("job_dir"):
        try:
            document = json.loads(
                (Path(job["job_dir"]) / "job.json").read_text(encoding="utf-8")
            )
            marker = document.get("verification")
        except (OSError, ValueError, AttributeError):
            marker = None
    if not isinstance(marker, dict):
        marker = None
    in_flight = marker.get("status") if marker else None
    try:
        record = load_task_record(data, project_id=project_id, task_id=task_id)
        task = record["task"] if record else None
        details = record["details"] if record else {}
    except (OSError, ValueError, KeyError):
        task, details = None, {}
    task = task or {}
    if not task.get("commit") and (marker or {}).get("commit"):
        task = {**task, "commit": marker["commit"]}
    stamp = verification_gate.stamp(task, details)
    if in_flight in {"not-verified", "stopped"}:
        return {**stamp, "state": in_flight, "summary": marker["reason"] + _seen_failures(marker)}
    if in_flight in {"queued", "running"} and not marker.get("rerun") and runner_gone(document):
        return {
            **stamp,
            "state": stamp["by"],
            "job_id": job.get("job_id"),
            "summary": (
                f"{stamp['summary']}; job {job.get('job_id')} stopped while "
                + ("queued and ran no verify commands" if in_flight == "queued"
                   else "its verify commands ran")
            ),
        }
    if in_flight == "queued":
        other = marker.get("waiting_for") or {}
        count = marker.get("commands")
        return {
            **stamp,
            "state": "queued",
            "job_id": job.get("job_id"),
            "commands": count,
            "queued_at": marker.get("at"),
            "waiting_for": other,
            "summary": (
                f"queued ({count if count is not None else '?'} commands at "
                f"{_short(marker.get('commit'))}, waiting for job {other.get('job_id') or '?'} "
                f"of card {other.get('task_id') or '?'})"
            ),
        }
    if in_flight == "running":
        count = marker.get("commands")
        return {
            **stamp,
            "state": "running",
            "job_id": job.get("job_id"),
            "commands": count,
            "started_at": marker.get("at"),
            "summary": (
                f"running ({count if count is not None else '?'} commands at "
                f"{_short(marker.get('commit'))}, started {marker.get('at')})"
            ),
        }
    reason = str((marker or {}).get("reason"))
    if reason.startswith(UNKNOWN):
        stamp["summary"] = f"{stamp['summary']}; {reason}"
    return {**stamp, "state": stamp["by"]}


def report_line(data_root, project_id, task_id):
    """`verification: <summary>` for the worker report header; never raises."""
    try:
        state = report_state(data_root, project_id, task_id)
    except Exception:  # the report is still readable without the stamp
        return ""
    return f"verification: {state['summary']}\n"
