"""Verification the dispatcher runs itself after a job (verification_gate VI-3, VI-5, VI-6).

A worker's own report is declared evidence. What satisfies the completion gate
is a record with authority ``dispatcher-observed``: commands the dispatcher ran
in the worker checkout, at the commit the fetch-back verified, after the job
ended. This module runs those commands and stores that record. Its only caller
is the job's post-processing hook; no CLI flag or MCP tool writes that authority.

The same module holds the VI-5 dispatch guard: after three dispatcher
verifications that failed at three different commits, the card goes back to a
person (``--force --force-reason`` records the decision to continue anyway).

Ordering: the job's terminal event is journaled before this runs, so the
controller wakes while verification may still be in flight. The job document
carries a ``running`` marker for that window; ``worker report`` and ``task show``
print ``verification: running/<summary>`` from it, and ``worker.verification-
recorded`` is journaled when the record is stored.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import time
from pathlib import Path

from . import diagnostics
from . import verification_gate
from .collaboration_registry import (
    CollaborationRegistryError,
    _atomic_write,
    _load_ledger,
    _now,
    default_data_root,
    load_ledger_outline,
    record_dispatcher_verification,
)
from .execution_outbox import change as journal

VERIFY_FAILURES_GATE = "verify_failures"
FAILING_COMMITS = 3
MAX_OUTPUT_TAIL = 2048
RECORD_LIMIT = 32768
DIRTY_PATHS_LIMIT = 10
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
# A verify command sees the checkout, not the dispatcher's session: controller
# variables, credential names and git location overrides never reach it.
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
    return {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("CONTINUITY_")
        and not _CREDENTIAL.search(key)
        and key not in _GIT_ENV_KEYS
    }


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
    text = _git(checkout, "status", "--porcelain")
    if text is None:
        return None, []
    paths = [line[3:].strip() for line in text.splitlines() if line.strip()]
    return bool(paths), paths[:DIRTY_PATHS_LIMIT]


def _mark(job, **state):
    """Persist the verification state on the job document for `worker report`."""
    try:
        path = Path(job["job_dir"]) / "job.json"
        current = json.loads(path.read_text(encoding="utf-8"))
        current["verification"] = {**state, "at": _now()}
        _atomic_write(path, current)
    except (OSError, ValueError, KeyError, TypeError):
        pass  # the marker is for the report; the record itself is the evidence


def _kill_group(process):
    try:
        if hasattr(os, "killpg"):
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except OSError:
        pass


def run_check(spec, checkout):
    """Run one verify command without a shell; returns its row for the record."""
    limit = int(spec.get("timeout_seconds") or verification_gate.DEFAULT_TIMEOUT_SECONDS)
    row = {
        "name": spec["name"],
        "command": spec["command"],
        "required": bool(spec.get("required", True)),
        "timeout_seconds": limit,
        "output_tail": "",
    }
    try:
        argv = shlex.split(spec["command"])
    except ValueError as exc:
        return {**row, "status": "not-run", "result": f"not run: {exc}"}
    if not argv:
        return {**row, "status": "not-run", "result": "not run: the command is empty"}
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            argv,
            cwd=str(checkout),
            env=_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
        )
    except OSError as exc:
        return {**row, "status": "not-run", "result": f"not run: {exc}"}
    output = b""
    try:
        output, _ = process.communicate(timeout=limit)
    except subprocess.TimeoutExpired:
        _kill_group(process)
        try:
            output, _ = process.communicate(timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
        row.update(
            status="fail",
            result=(
                f"timeout in {time.monotonic() - started:.2f}s "
                f"(limit {limit}s; process group killed)"
            ),
        )
    else:
        row.update(
            status="pass" if process.returncode == 0 else "fail",
            result=f"{process.returncode} in {time.monotonic() - started:.2f}s",
        )
    row["output_tail"] = output[-MAX_OUTPUT_TAIL:].decode("utf-8", "replace")
    return row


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
    """Halve the longest output tail until the record fits the ledger's size limit."""
    while len(json.dumps(record, ensure_ascii=False).encode()) > RECORD_LIMIT:
        if record.get("diagnostics"):
            values = record["diagnostics"]
            if len(values) > 1:
                del values[len(values) // 2 :]
                continue
            message = values[0].get("message", "")
            if message:
                values[0]["message"] = message[: max(1, len(message) // 2)]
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
    return outcome


def _earlier_pass(data, project_id, tip, commands, registered, diagnostic_source):
    """(card, record) of a clean, passing run of the same commands at this commit.

    A review, or a job that changed nothing, ends at a commit the dispatcher
    has often verified already; running the whole suite again tells nothing new.
    Failed runs are never reused, nor runs under another time limit. Like every
    record this one speaks for the commit: files Git ignores are not compared.
    """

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

    def usable(details):
        for record in reversed(details.get("verification_records") or []):
            if (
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
            ):
                return record
        return None

    details = load_ledger_outline(data, project_id, detail=usable)["task_details"]
    found = [(card, record) for card, record in details.items() if record]
    return max(found, key=lambda row: row[1].get("recorded_at") or "", default=(None, None))


def _nothing_to_verify(job, result, data, project_id, task_id, tip):
    """Why a job that left its clean checkout as it found it needs no run, or None.

    A review changes nothing; its report names the commit it read, and the gate
    asks no run for that. A job that failed before it changed anything has
    nothing to show, unless its card names a commit of an earlier round.
    """
    review = job.get("task_mode") == "review"
    if not review and result.get("status") == "completed":
        return None
    if tip != (job.get("round_start") or {}).get("head"):
        return None
    if not review:
        ledger = load_ledger_outline(data, project_id, detail=lambda _details: None)
        task = next((t for t in ledger["tasks"] if t.get("task_id") == task_id), {})
        if task.get("commit"):
            return None
    return f"the {'review' if review else 'failed job'} changed nothing at {_short(tip)}"


def after_job(job, result, fetch):
    """Run the verify commands for a finished job and record what the dispatcher saw.

    Never raises: the job result stands, and each outcome is reported in the
    returned dict (``none``, ``skipped``, ``pass``/``fail`` or ``error``).
    """
    data = Path(job.get("data_root") or default_data_root())
    project_id, task_id = job["project_id"], job["task_id"]
    try:
        commands, source = commands_for(data, project_id, job)
        registered, diagnostic_source = registered_checks_for(data, project_id)
    except Exception as exc:  # informational; the job result stands
        return {"status": "error", "reason": str(exc)[:300]}
    if not commands and not registered:
        return {"status": "none"}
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
    dirty, dirty_paths = _dirty(checkout)
    if dirty is False and source["origin"] != "job":
        reason = _nothing_to_verify(job, result, data, project_id, task_id, tip)
        if reason:
            return _skipped(job, data, project_id, task_id, reason, len(commands))
        card, earlier = _earlier_pass(
            data, project_id, tip, commands, registered, diagnostic_source
        )
        if earlier:
            try:
                stored = record_dispatcher_verification(
                    data,
                    project_id,
                    task_id,
                    {
                        **earlier,
                        "job_id": job.get("job_id"),
                        "reused_from": earlier.get("reused_from")
                        or {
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
    _mark(job, status="running", commit=tip, commands=len(commands))
    checks = [run_check(spec, checkout) for spec in commands]
    diagnostic_result = diagnostics.run_registered_checks(
        data,
        project_id,
        checkout,
        changed=diagnostics.changed_files(
            checkout,
            diagnostic_source.get("root"),
            diagnostic_source.get("ref", "refs/heads/main"),
        ),
    )
    if not commands and not diagnostic_result["checks"]:
        return {"status": "none"}
    for row in diagnostic_result["checks"]:
        checks.append(
            {
                "name": f"check:{row['id']}",
                "command": row["command"],
                "required": next(
                    spec.get("severity", "error") == "error"
                    for spec in registered
                    if spec["id"] == row["id"]
                ),
                "timeout_seconds": next(
                    spec.get("timeout_seconds", verification_gate.DEFAULT_TIMEOUT_SECONDS)
                    for spec in registered
                    if spec["id"] == row["id"]
                ),
                "output_tail": row.get("output_tail", ""),
                "status": "fail" if row["status"] == "fail" else "pass",
                "result": (
                    f"{row['status']} in {row['seconds']:.3f}s"
                    + (f": {diagnostics.render_summary(row['diagnostics'])}" if row["diagnostics"] else "")
                ),
            }
        )
    checks = checks[:64]
    record = _fit(
        {
            "commit": tip,
            "actor": "dispatcher",
            "job_id": job.get("job_id"),
            "checks": checks,
            "unverified": [
                f"{c['name']}: {c['result']}" for c in checks if c["status"] == "not-run"
            ],
            "dirty": dirty,
            "dirty_paths": dirty_paths,
            "policy": source,
            "diagnostics": diagnostic_result["diagnostics"],
            "diagnostics_counts": diagnostic_result["counts"],
            "diagnostics_policy": diagnostic_source,
            "diagnostics_changed_files": diagnostic_result["changed_files"],
            "fetch_status": fetch.get("status") if isinstance(fetch, dict) else None,
        }
    )
    summary = _summary(checks)
    try:
        stored = record_dispatcher_verification(data, project_id, task_id, record)
    except Exception as exc:
        reason = str(exc)[:300]
        _mark(job, status="error", commit=tip, reason=reason)
        return {"status": "error", "commit": tip, "reason": reason, **summary}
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
    }
    _mark(
        job, status=outcome["status"], commit=outcome["commit"],
        passed=summary["passed"], failed=summary["failed"], **reused,
    )
    try:
        journal(
            data, project_id, "worker.verification-recorded", task_id,
            job_id=job.get("job_id"), outcome=outcome["status"], commit=outcome["commit"],
            passed=summary["passed"], failed=summary["failed"],
            not_run=summary["not_run"], required_failed=summary["required_failed"],
            dirty=outcome["dirty"], source=source["origin"], **reused,
        )
    except (OSError, ValueError, KeyError):
        pass
    return outcome


# ---------------------------------------------------------------- VI-5


def _required_failures(record):
    return [
        c["name"]
        for c in record.get("checks") or []
        if isinstance(c, dict) and c.get("required") and c.get("status") != "pass"
    ]


def failing_commits(details):
    """The last FAILING_COMMITS dispatcher records when each failed at its own commit."""
    observed = [
        r
        for r in (details or {}).get("verification_records") or []
        if isinstance(r, dict)
        and r.get("authority") == verification_gate.DISPATCHER_AUTHORITY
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


def _verify_failures_refusal(task, project_id, records, *, data):
    """Refuse the dispatch with the rule, its basis and the ways forward."""
    lines = [
        f"cannot dispatch card {task['task_id']}: its last {len(records)} dispatcher-run "
        "verifications failed at different commits, so the verify-failures gate "
        "returns the card to a person instead of starting another attempt under "
        "the same checks.",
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
            _verify_failures_refusal(task, project_id, records, data=data)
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


def report_state(data_root, project_id, task_id):
    """The verification stamp for `worker report` and `task show`.

    ``state`` is ``running`` while the dispatcher's commands are in flight (the
    job document's marker), else who verified the card's commit: ``dispatcher``,
    ``executor`` or ``none``. A worker that never reported a commit is stamped
    at the tip the dispatcher verified. ``summary`` is the one-line answer of VI-6.
    """
    from .worker_dispatch import _indexed_job
    from .collaboration_registry import load_task_record

    data = Path(data_root or default_data_root())
    marker = None
    job = _indexed_job(data, project_id, task_id)
    if job and job.get("job_dir"):
        try:
            marker = json.loads(
                (Path(job["job_dir"]) / "job.json").read_text(encoding="utf-8")
            ).get("verification")
        except (OSError, ValueError, AttributeError):
            marker = None
    if not isinstance(marker, dict):
        marker = None
    running = marker if marker and marker.get("status") == "running" else None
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
    if running:
        count = running.get("commands")
        return {
            **stamp,
            "state": "running",
            "job_id": job.get("job_id"),
            "commands": count,
            "started_at": running.get("at"),
            "summary": (
                f"running ({count if count is not None else '?'} commands at "
                f"{_short(running.get('commit'))}, started {running.get('at')})"
            ),
        }
    return {**stamp, "state": stamp["by"]}


def report_line(data_root, project_id, task_id):
    """`verification: <summary>` for the worker report header; never raises."""
    try:
        state = report_state(data_root, project_id, task_id)
    except Exception:  # the report is still readable without the stamp
        return ""
    return f"verification: {state['summary']}\n"
