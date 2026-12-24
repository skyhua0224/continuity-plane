"""Project-local run bindings and replayable card projections, never State claims."""

import re
from pathlib import Path

from .collaboration_registry import (
    CollaborationRegistryError,
    _ASSIGNEE_RE,
    _atomic_write,
    _ledger_path,
    _load_ledger,
    _locked,
    _now,
    _record_change,
    default_data_root,
    latest_change_cursor,
)


# Finish reasons that mean the process vanished rather than ended; the job is lost.
LOST_REASONS = frozenset({"process-lost", "process-not-alive", "process-identity-changed"})
_RETRY_SUFFIX = re.compile(r"-retry-\d+$")


def job_id_of(attempt_id):
    """The job an attempt belongs to; in-job retries append `-retry-N`."""
    return _RETRY_SUFFIX.sub("", attempt_id or "")


EXIT_WITHOUT_SUBMIT_NOTE = "Worker exited without submitting for review; controller decides"


def latest_instruction(card, binding):
    """The card's next_action, or the one the unsubmitted-exit note displaced."""
    if card.get("next_action") != EXIT_WITHOUT_SUBMIT_NOTE:
        return card.get("next_action")
    return binding.get("displaced_next_action") or "Continue assigned work"


def mark_execution_submitted(data_root, *, project_id, task_id, assignee):
    """Record an explicit submission made by the currently running executor."""
    root = Path(data_root or default_data_root())
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        binding = ledger.get("execution_bindings", {}).get(task_id, {})
        if binding.get("status") != "running" or binding.get("assignee") != assignee:
            return False
        binding["submitted_for_review"] = True
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
    from .verification_gate import review_submission_gate_mode

    if review_submission_gate_mode(root, project_id) == "off":
        return True

    from .collaboration_registry import load_task_record

    record = load_task_record(root, project_id=project_id, task_id=task_id)
    if record is not None:
        from .verification_gate import record_review_submission

        observation = record_review_submission(
            root,
            project_id,
            record["task"],
            record["details"],
            actor=assignee,
            attempt_id=binding.get("attempt_id"),
        )
        if observation.get("bundle_error"):
            with _locked(path):
                ledger = _load_ledger(root, project_id)
                current = ledger.get("execution_bindings", {}).get(task_id, {})
                if current.get("attempt_id") == binding.get("attempt_id"):
                    current["submission_write_error"] = observation["bundle_error"]
                    ledger["updated_at"] = _now()
                    _atomic_write(path, ledger)
        else:
            with _locked(path):
                ledger = _load_ledger(root, project_id)
                details = ledger.setdefault("task_details", {}).setdefault(task_id, {})
                details["submission"] = {
                    "state": "requested",
                    "attempt_id": binding.get("attempt_id"),
                    "commit": observation["bundle"].get("commit"),
                    "integration_ref": observation["bundle"].get("integration_ref"),
                    "integration_commit": observation["bundle"].get("integration_commit"),
                    "required_check_ids": observation["bundle"].get("required_check_ids", []),
                    "check_definition_sha256": observation["bundle"].get("check_definition_sha256"),
                    "evidence_refs": observation["bundle"].get("dispatcher_evidence_refs", []),
                    "result": "pending",
                    "held_reason": None,
                }
                ledger["updated_at"] = _now()
                _atomic_write(path, ledger)
    return True


def record_job_outcome(
    root, project_id, task_id, *, attempt_id, assignee, status, return_code=None,
    reason=None, finished_at=None, **details
):
    """Journal the one terminal job event: job.completed|failed|interrupted|lost."""
    outcome = "lost" if reason in LOST_REASONS else status
    job_id = job_id_of(attempt_id)
    report = details.pop("report", None)
    event = _record_change(
        root,
        project_id,
        f"job.{outcome}",
        task_id,
        event_id=f"job:{task_id}:{job_id}:{outcome}",
        job_id=job_id,
        attempt_id=attempt_id,
        assignee=assignee,
        status=status,
        return_code=return_code,
        reason=reason,
        finished_at=finished_at or _now(),
        **{
            key: details[key]
            for key in (
                "failure_class",
                "retryable",
                "available_at",
                "error_excerpt",
                "model",
                "elapsed_seconds",
                "usage",
                "runtime_env",
            )
            if details.get(key) is not None
        },
    )
    # This is a local append-only request.  It deliberately does not invoke a
    # controller client or wait for another host.  The relay owns that effect.
    try:
        from .controller_wake import request_wake

        request_wake(
            root,
            project_id,
            task_id,
            job_id=job_id,
            attempt_id=attempt_id,
            assignee=assignee,
            status=status,
            reason=reason,
            failure_class=details.get("failure_class"),
            error_excerpt=details.get("error_excerpt"),
            model=details.get("model"),
            usage=details.get("usage"),
            report=report,
            commit_warning=details.get("commit_warning"),
            finished_at=event.get("finished_at") if event else finished_at,
        )
    except (OSError, ValueError):
        # A wake request is advisory.  The worker terminal fact and its normal
        # outbox/replay path must remain independent of wake metadata failures.
        pass
    return event


class ExecutionBindingError(CollaborationRegistryError):
    """An execution was rejected before its child command could start."""


def bind_execution(
    data_root,
    *,
    project_id,
    task_id,
    assignee,
    attempt_id,
    expected_previous=None,
    require_idle=False,
    expected_scope=None,
    expected_updated_at=None,
    model=None,
):
    if not isinstance(attempt_id, str) or not attempt_id or len(attempt_id) > 128:
        raise CollaborationRegistryError("attempt_id must contain 1–128 characters")
    if not isinstance(assignee, str) or _ASSIGNEE_RE.fullmatch(assignee) is None:
        raise CollaborationRegistryError("assignee is invalid")
    root = Path(data_root or default_data_root())
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        card = next((row for row in ledger["tasks"] if row["task_id"] == task_id), None)
        if card is None:
            raise CollaborationRegistryError(
                "task_id does not exist; create the card before starting a worker"
            )
        if card["assignee"] not in (None, assignee):
            raise ExecutionBindingError("task is assigned to another executor")
        if card["status"] in {
            "merged",
            "completed",
            "accepted",
            "rejected",
            "superseded",
        }:
            raise ExecutionBindingError(
                "task is closed; create a successor card for another run"
            )
        bindings = ledger.setdefault("execution_bindings", {})
        previous = bindings.get(task_id, {})
        from .delivery_records import scope_hash

        scope_sha = scope_hash(
            card, ledger.get("task_details", {}).get(task_id, {}).get("body")
        )
        if (expected_scope is not None and expected_scope != scope_sha) or (
            expected_updated_at is not None and expected_updated_at != card["updated_at"]
        ):
            raise ExecutionBindingError(
                "task changed after prompt preparation; rebuild the dispatch from the current card"
            )
        if (
            expected_previous is not None
            and previous.get("attempt_id") != expected_previous
        ):
            raise ExecutionBindingError(
                "attempt was superseded; the older supervisor must not retry or reclaim it"
            )
        if (
            expected_previous is not None
            and previous.get("scope_sha256")
            and previous["scope_sha256"] != scope_sha
        ):
            raise ExecutionBindingError(
                "task scope changed; rebuild the assigned prompt before retrying"
            )
        card["next_action"] = latest_instruction(card, previous)
        if require_idle and previous.get("status") == "running":
            raise ExecutionBindingError(
                "task already has running attempt "
                + str(previous.get("attempt_id"))
                + "; inspect the actual worker or use another isolated task/worktree"
            )
        used = list(previous.get("used_attempt_ids", []))
        if previous.get("attempt_id") and previous["attempt_id"] not in used:
            used.append(previous["attempt_id"])
        if attempt_id in used:
            raise CollaborationRegistryError(
                "attempt_id was already used; use a new attempt id"
            )
        card["assignee"] = assignee
        if card["status"] != "active":
            card["status"] = "dispatched"
        card["blocked_reason"] = None
        card["updated_at"] = _now()
        details = ledger.setdefault("task_details", {}).setdefault(task_id, {})
        details.pop("verdict_corrections", None)
        details.pop("last_verdict_error", None)
        bindings[task_id] = {
            "attempt_id": attempt_id,
            "assignee": assignee,
            "status": "running",
            "used_attempt_ids": used + [attempt_id],
            "scope_sha256": scope_sha,
            "model": model,
            "event_start_cursor": latest_change_cursor(root, project_id=project_id),
            "submitted_for_review": False,
            "bound_at": _now(),
        }
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)
    try:
        from .controller_wake import supersede_task_wakes

        new_job_id = job_id_of(attempt_id)
        supersede_task_wakes(
            root,
            project_id,
            task_id,
            superseded_by=f"job:{new_job_id}",
            keep_job_id=new_job_id,
        )
    except (OSError, ValueError):
        pass


def record_execution_process(
    data_root,
    *,
    project_id,
    task_id,
    attempt_id,
    pid,
    host_id,
    process_identity=None,
    started_at=None,
    observed_cwd=None,
    observed_head=None,
    observed_branch=None,
    observation_error=None,
    observed_source=None,
    process_cwd=None,
):
    """Attach owned-process identity after spawn without weakening the binding gate.

    observed_source says how the checkout was found (process, descendant or
    card-worktree); process_cwd is the launched process's own cwd when a
    wrapper ran from elsewhere.
    """

    if type(pid) is not int or pid <= 0:
        raise CollaborationRegistryError("execution pid is invalid")
    if not isinstance(host_id, str) or not host_id or len(host_id.encode()) > 255:
        raise CollaborationRegistryError("execution host identity is invalid")
    if process_identity is not None and (
        not isinstance(process_identity, str) or len(process_identity.encode()) > 256
    ):
        raise CollaborationRegistryError("execution process identity is invalid")
    root = Path(data_root or default_data_root())
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        binding = ledger.get("execution_bindings", {}).get(task_id, {})
        if (
            binding.get("status") != "running"
            or binding.get("attempt_id") != attempt_id
        ):
            raise CollaborationRegistryError(
                "execution binding changed before process identity was recorded"
            )
        binding.update(
            pid=pid,
            host_id=host_id,
            process_identity=process_identity,
            started_at=started_at or _now(),
            observed_cwd=observed_cwd,
            observed_head=observed_head,
            observed_branch=observed_branch,
            observation_error=observation_error,
            observed_source=observed_source,
            **({"process_cwd": process_cwd} if process_cwd else {}),
        )
        ledger["updated_at"] = _now()
        _atomic_write(path, ledger)


def finish_execution(
    data_root,
    *,
    project_id,
    task_id,
    assignee,
    attempt_id,
    status,
    return_code,
    reason=None,
    event_prefix="attempt",
    replay=False,
    report=None,
    retrying=False,
    **details,
):
    """Project one attempt's end onto the card.

    `retrying` marks a failure the same job is about to retry: it journals
    `attempt.retrying` (not terminal) instead of `attempt.finished` + `job.*`.
    """
    if status not in {"completed", "failed", "interrupted"}:
        raise CollaborationRegistryError("execution finish status is invalid")
    root = Path(data_root or default_data_root())
    path = _ledger_path(root, project_id)
    with _locked(path):
        ledger = _load_ledger(root, project_id)
        card = next((row for row in ledger["tasks"] if row["task_id"] == task_id), None)
        binding = ledger.get("execution_bindings", {}).get(task_id, {})
        current = (
            binding.get("attempt_id") == attempt_id
            and binding.get("assignee") == assignee
        )
        if replay and not (current and binding.get("status") == "running"):
            return {
                "card_status": card["status"] if card else None,
                "card_projection": "already-applied",
            }
        projection = "ignored-stale"
        if current:
            if binding.get("status") != "running":
                return {
                    "card_status": card["status"] if card else None,
                    "card_projection": "already-applied",
                }
            projection = "preserved"
            submitted = bool(binding.get("submitted_for_review"))
            # Only a clean exit on a still-open card needs the submission
            # check; skip the journal read (under the ledger lock) otherwise.
            needs_submission_check = (
                status == "completed"
                and card is not None
                and card["assignee"] == assignee
                and card["status"] in {"active", "dispatched"}
            )
            if (
                needs_submission_check
                and not submitted
                and binding.get("event_start_cursor") is not None
            ):
                from .collaboration_registry import list_changes

                cursor = binding["event_start_cursor"]
                while True:
                    page = list_changes(
                        root,
                        project_id=project_id,
                        since=cursor,
                        max_results=500,
                    )
                    submitted = submitted or any(
                        row.get("event") == "task.updated"
                        and row.get("task_id") == task_id
                        and row.get("status") == "ready-for-review"
                        and row.get("actor") == assignee
                        for row in page["changes"]
                    )
                    next_cursor = page["next_cursor"]
                    if submitted or not page["truncated"] or next_cursor <= cursor:
                        break
                    cursor = next_cursor
            if (
                card
                and card["assignee"] == assignee
                and card["status"] in {"active", "dispatched"}
            ):
                from .verification_gate import review_submission_gate_mode

                enforced_submission = (
                    status == "completed"
                    and submitted
                    and review_submission_gate_mode(root, project_id) == "enforce"
                )
                if status == "completed" and submitted and not enforced_submission:
                    card["status"] = "ready-for-review"
                    card["blocked_reason"] = None
                    binding["exit_without_submit"] = False
                elif enforced_submission:
                    card["status"] = "active"
                    card["blocked_reason"] = None
                    card["next_action"] = "Dispatcher is evaluating same-commit review evidence."
                    binding["exit_without_submit"] = False
                elif status == "completed":
                    card["status"] = "active"
                    card["blocked_reason"] = None
                    binding["exit_without_submit"] = True
                    if card["next_action"] != EXIT_WITHOUT_SUBMIT_NOTE:
                        binding["displaced_next_action"] = card["next_action"]
                    card["next_action"] = EXIT_WITHOUT_SUBMIT_NOTE
                    if card["result"] is None:
                        card["result"] = "Worker exited successfully without submitting for review."
                else:
                    card["status"] = "blocked"
                    binding.pop("exit_without_submit", None)
                    blocked = reason or status
                    if retrying and details.get("resume_at"):
                        blocked += f": waiting to auto-resume at {details['resume_at']}"
                    if details.get("error_excerpt"):
                        blocked += f": {details['error_excerpt']}"
                    card["blocked_reason"] = blocked[:1024]
                card["updated_at"] = _now()
                projection = "updated"
            # Evidence delivery is independent of status projection. A worker
            # may already have submitted/completed its card before exiting.
            # Only the current attempt and unchanged executor may attach it.
            if report and card and card["assignee"] == assignee:
                import hashlib

                text = report.get("text", "")
                if isinstance(text, str) and 0 < len(text.encode()) <= 65536:
                    task_details = ledger.setdefault("task_details", {}).setdefault(task_id, {})
                    writing_warnings: list[dict[str, str]] = []
                    try:
                        from .report_writing import lint_for_card

                        writing_warnings = lint_for_card(
                            text,
                            data_root=root,
                            project_id=project_id,
                            task=card,
                            details=task_details,
                        )
                    except Exception:
                        # Writing checks are advisory and must never block job completion.
                        writing_warnings = []
                    stored_report = {
                        k: v for k, v in report.items() if k != "writing_warnings"
                    }
                    task_details["report"] = {
                        **stored_report,
                        "bytes": len(text.encode()),
                        "sha256": hashlib.sha256(text.encode()).hexdigest(),
                        "attempt_id": attempt_id,
                        "commit": card.get("commit"),
                        "recorded_at": _now(),
                        **({"writing_warnings": writing_warnings} if writing_warnings else {}),
                    }
                    if writing_warnings:
                        task_details["writing_warnings"] = writing_warnings
                    else:
                        task_details.pop("writing_warnings", None)
        result = {
            "card_status": card["status"] if card else None,
            "card_projection": projection,
        }
        # Journal first. If the ledger write fails, daemon replay reapplies this
        # projection. Stable event IDs make that replay idempotent.
        phase = "retrying" if retrying else "finished"
        finish_event = _record_change(
            root,
            project_id,
            f"{event_prefix}.{phase}",
            task_id,
            event_id=f"{event_prefix}:{task_id}:{attempt_id}:{phase}",
            attempt_id=attempt_id,
            **({"job_id": job_id_of(attempt_id)} if event_prefix == "attempt" else {}),
            assignee=assignee,
            status=status,
            return_code=return_code,
            reason=reason,
            finished_at=details.pop("finished_at", _now()),
            card_status=card["status"] if card else None,
            card_projection="pending"
            if current and projection == "updated"
            else projection,
            projection_target=result["card_status"]
            if projection == "updated"
            else None,
            **details,
            **({"report": report} if report else {}),
        )
        if finish_event:
            result["finished_at"] = finish_event.get("finished_at")
            result["cursor"] = finish_event.get("cursor")
        if event_prefix == "attempt" and not retrying:
            record_job_outcome(
                root,
                project_id,
                task_id,
                attempt_id=attempt_id,
                assignee=assignee,
                status=status,
                return_code=return_code,
                reason=reason,
                finished_at=finish_event.get("finished_at") if finish_event else None,
                report=report,
                **details,
            )
        if current:
            binding.update(
                status=status,
                reason=reason,
                return_code=return_code,
                finished_at=finish_event.get("finished_at")
                if finish_event
                else _now(),
                finished_cursor=finish_event.get("cursor") if finish_event else None,
            )
            if "failure_class" in details:
                binding["failure_class"] = details["failure_class"]
            if observed_cwd := details.get("observed_cwd"):
                binding["observed_cwd"] = observed_cwd
            if observed_head := details.get("observed_head"):
                binding["observed_head"] = observed_head
            if observed_branch := details.get("observed_branch"):
                binding["observed_branch"] = observed_branch
            ledger["updated_at"] = _now()
            _atomic_write(path, ledger)
            _record_change(
                root,
                project_id,
                "task.run-projected",
                task_id,
                event_id=f"{event_prefix}:{task_id}:{attempt_id}:projected",
                attempt_id=attempt_id,
                assignee=assignee,
                **result,
            )
        return result
