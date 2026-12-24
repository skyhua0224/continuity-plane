"""Explicit provider adapters around prompt assembly, supervisor, session and report capture."""

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
import hashlib
import math
from datetime import UTC, datetime
from pathlib import Path
from .controller_token import add_controller_token
from . import runtime_env, worker_kill_guard
from .collaboration_registry import (
    _atomic_write,
    _load_ledger,
    _locked,
    CollaborationRegistryError,
    default_data_root,
    iter_changes,
    list_projects,
    project_data_dir,
    resolve_project,
)
from . import job_timeline, job_trace
from .execution_lifecycle import latest_instruction
from .runtime_origin import PROVIDERS
from .supervisor import (
    AUTO_RESUME_ATTEMPTS,
    AUTO_RESUME_BACKOFF_SECONDS,
    AUTO_RESUME_HORIZON_SECONDS,
)

# A provider rate limit without a long reset resumes the same session after a
# short, bounded backoff before any other model is tried.
RATE_LIMIT_RETRIES = 3
RATE_LIMIT_BACKOFF_SECONDS = 10
RATE_LIMIT_MAX_WAIT_SECONDS = 120
# A rate limit, capacity error or near quota reset that outlasts those short
# resumes waits inside the job and resumes the same session (see supervisor).
AUTO_RESUME_PROMPT = (
    "The provider paused this session (rate limit or capacity) and it was resumed "
    "automatically. Continue the assigned task from where you stopped; do not repeat "
    "completed steps."
)
DEFAULT_TIMEOUT_SECONDS = 24 * 60 * 60
DEFAULT_CONTINUATION = "Continue the assigned task; preserve completed progress."
DEFAULT_IDLE_TIMEOUT_SECONDS = 90 * 60
LEGACY_TIMEOUT_SECONDS = 3600
LEGACY_IDLE_TIMEOUT_SECONDS = 600
REPORT_SUMMARY_BYTES = 2048
REPORT_SUMMARY_HEADINGS = 25
MAX_JOB_HISTORY = 5000



def report_headings(text: str) -> str:
    """Markdown headings with the character offset to page to (outside code fences)."""
    rows, fenced, position = [], False, 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and re.match(r"#{1,6}\s+\S", line):
            rows.append(f"{stripped[:90]} @{position}")
        position += len(line)
    if not rows:
        return ""
    shown = rows[:REPORT_SUMMARY_HEADINGS]
    omitted = len(rows) - len(shown)
    return (
        "headings (read from @offset with --offset):\n"
        + "\n".join(shown)
        + (f"\n… {omitted} more\n" if omitted else "\n")
        + "---\n"
    )

def _write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".worker-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        from .persistent_storage import sync_directory

        sync_directory(path.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


LOG_CAP = 16 * 1024 * 1024


class Capture:
    """Appends a job's output to its log and reads the same rows into a job trace."""

    def __init__(self, directory, test_commands=()):
        self.directory = Path(directory)
        self.pending = b""
        self.log_bytes = 0
        self.log_truncated = False
        self.terminal_failure = None
        self.policy_seen = False
        # agy tool steps started but not finished; at a `result` row the ones
        # still open become the turn's pending background work.
        self.open_steps = {}
        self.pending_background = []
        self.quota_events = []
        # Every row the job writes is also accumulated here (bounded), so
        # usage and behaviour are known at job end without reading the log again.
        self.trace = job_trace.Trace(test_commands)
        self.directory.mkdir(parents=True, exist_ok=True)
        log_path = self.directory / "output.jsonl"
        log_path.touch(exist_ok=True)
        self.log = log_path.open("r+b")
        self.log_bytes = self.log.seek(0, os.SEEK_END)  # an earlier attempt may have written here

    def _compact(self):
        """Keep the start and the latest quarter, cut at line ends. Runs once per several MiB, not per chunk."""
        self.log_truncated = True
        self.log.flush()
        self.log.seek(0)
        head = self.log.read(LOG_CAP // 16)
        head = head[: head.rfind(b"\n") + 1]
        self.log.seek(max(len(head), self.log_bytes - LOG_CAP // 4))
        tail = self.log.read()
        tail = tail[tail.find(b"\n") + 1 :]
        self.log.seek(0)
        self.log.write(head + tail)
        self.log.truncate()
        self.log_bytes = len(head) + len(tail)

    def __call__(self, chunk):
        if self.log_bytes + len(chunk) > LOG_CAP:
            self._compact()
        kept = chunk[-(LOG_CAP // 2) :]
        self.log_truncated |= len(kept) < len(chunk)
        self.log.write(kept)
        self.log_bytes += len(kept)
        self.log.flush()
        self.pending += chunk
        while b"\n" in self.pending:
            line, self.pending = self.pending.split(b"\n", 1)
            if len(line) > job_trace.MAX_LINE_BYTES:
                continue
            # The trace decodes once for both: it counts what it does not read
            # and hands back the row for the log's other readers below.
            row = self.trace.feed_bytes(line)
            if not isinstance(row, dict):
                continue
            kind = row.get("type")
            agy_event = row.get("event")
            if kind in {"rate_limit_event", "rate_limits", "rate_limits_updated"} and len(self.quota_events) < 32:
                self.quota_events.append(row)
            agy_result = row.get("result") if agy_event == "result" else None
            if agy_event == "result" and not isinstance(agy_result, dict):
                continue
            if agy_event == "result":
                status = agy_result.get("status")
                failed = status == "ERROR"
                completed = status == "SUCCESS"
                error = agy_result.get("error")
            else:
                failed = kind == "turn.failed" or (kind == "result" and row.get("is_error"))
                completed = kind == "turn.completed" or kind == "result"
                error = row.get("error") or row.get("result")
            if failed:
                error = str(error or "provider-reported-failure")
                from .retry_policy import policy_refusal

                self.policy_seen |= policy_refusal(error)
                self.terminal_failure = error[:8192]
            elif completed:
                self.terminal_failure = None
            self._track_steps(agy_event, row)
            if agy_event == "init":
                thread = row.get("conversation_id")
            elif kind == "thread.started":
                thread = row.get("thread_id")
            else:
                thread = row.get("session_id")
            if isinstance(thread, str) and re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", thread
            ):
                _write(self.directory / "thread", thread)
            report = None
            if (
                kind == "item.completed"
                and isinstance(row.get("item"), dict)
                and row["item"].get("type") == "agent_message"
            ):
                report = row["item"].get("text")
            if kind == "result":
                report = row.get("result")
            elif agy_event == "result":
                report = agy_result.get("response")
            if isinstance(report, str) and 0 < len(report.encode()) <= 65536:
                _write(self.directory / "report.md", report)
        if len(self.pending) > 2097152:
            self.pending = b""

    def _track_steps(self, agy_event, row):
        if agy_event == "init":
            self.open_steps = {}
            self.pending_background = []
        elif agy_event == "step_update":
            step = row.get("step_update")
            if not isinstance(step, dict) or step.get("step_type") != "tool":
                return
            key = (str(step.get("conversation_id")), str(step.get("step_index")))
            if step.get("state") != "ACTIVE":
                self.open_steps.pop(key, None)
            elif len(self.open_steps) < 256 or key in self.open_steps:
                info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
                params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
                detail = next(
                    (
                        params[name]
                        for name in ("CommandLine", "toolSummary", "Description")
                        if isinstance(params.get(name), str) and params[name].strip()
                    ),
                    "",
                )
                previous = self.open_steps.get(key) or {}
                self.open_steps[key] = {
                    "tool": str(step.get("tool_name") or info.get("name") or "tool")[:64],
                    "step": step.get("step_index"),
                    "summary": " ".join(detail.split())[:160] or previous.get("summary", ""),
                }
        elif agy_event == "result":
            self.pending_background = list(self.open_steps.values())[:20]
            self.open_steps = {}

    @property
    def stop_failure(self):
        """(stop reason, failure class, message) when the last turn's reason left the work undone."""
        reason = self.trace.stop_reason
        found = job_trace.STOP_FAILURES.get(reason)
        return (reason, *found) if found else None

    def finish_attempt(self):
        if self.pending:
            self(b"\n")

    def usage_brief(self, attempt_id=None, wall_seconds=None):
        """One bounded usage line for the terminal event and the controller wake."""
        self.trace.finish()
        return job_trace.usage_short(
            job_trace.summarize(self.trace, attempt_id=attempt_id, wall_seconds=wall_seconds)
        )

    def close(self):
        try:
            self.finish_attempt()
        except Exception:
            pass
        self.trace.finish()
        try:
            self.log.close()
        except OSError:
            pass


def configure(
    data_root,
    *,
    model,
    provider,
    provider_model=None,
    executable=None,
    argv=None,
    resume_argv=None,
    profile_provider=None,
    official_subscription=False,
    tier=None,
    account=None,
    account_home=None,
    channel=None,
    execution_host=None,
):
    from .channel_capacity import validate_channel
    from .dispatch_health import validate_account
    from .model_constraints import TIERS

    if tier is not None and tier not in TIERS:
        raise ValueError(
            f"tier {tier!r} is invalid; valid tiers: {', '.join(reversed(TIERS))}"
        )
    if account not in (None, ""):
        account = validate_account(account)
    if account_home not in (None, ""):
        account_home = str(Path(account_home).expanduser().resolve())
    if channel not in (None, ""):
        channel = validate_channel(channel)
    from .execution_host import validate as validate_execution_host
    execution_host = validate_execution_host(execution_host)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", model) or provider not in PROVIDERS:
        raise ValueError("invalid model/provider adapter")
    if provider == "custom" and (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(v, str) and v for v in argv)
    ):
        raise ValueError("custom adapter needs a nonempty argv array")
    if profile_provider is not None and profile_provider not in PROVIDERS:
        raise ValueError("profile-provider must identify a local client namespace")
    if provider != "custom" and profile_provider not in (None, provider):
        raise ValueError("native adapter profile must match its client provider")
    if profile_provider is None:
        name = Path(argv[0]).name if argv else ""
        profile_provider = (
            provider
            if provider != "custom"
            else name
            if name in {"codex", "claude"}
            else "custom"
        )
    path = Path(data_root or default_data_root()) / "executor-adapters.json"
    value = dict(
        model=model,
        provider=provider,
        provider_model=provider_model or model,
        executable=executable or {"antigravity": "agy", "codex": "codex"}.get(provider, "claude"),
        argv=argv,
        resume_argv=resume_argv,
        profile_provider=profile_provider,
        official_subscription=bool(official_subscription),
    )
    if tier is not None:
        value["tier"] = tier
    if account:
        value["account"] = account
    if account_home:
        value["account_home"] = account_home
    if channel:
        value["channel"] = channel
    if execution_host:
        value["execution_host"] = execution_host
    from .runtime_origin import current
    from .vocabulary_memory import _SECRET_RE

    if _SECRET_RE.search(json.dumps([argv, resume_argv])) or any(
        re.fullmatch(r"--(?:api[-_]key|token|password|secret)(?:=.*)?", v, re.I)
        for v in [*(argv or []), *(resume_argv or [])]
    ):
        raise ValueError(
            "adapter argv must not store credentials; use the provider's own host-local login/environment"
        )
    value["execution_origin"] = current(profile_provider)
    if provider == "antigravity":
        from .agy_probe import model_efforts, model_entry, models

        entries = models(value["executable"])
        model_entry(value["provider_model"], entries)
        value["efforts"] = model_efforts(value["provider_model"], entries)
    with _locked(path):
        profiles = json.loads(path.read_text()) if path.exists() else {}
        if tier is None and (profiles.get(model) or {}).get("tier"):
            value["tier"] = profiles[model]["tier"]  # reconfiguring keeps the label
        if account is None and (profiles.get(model) or {}).get("account"):
            value["account"] = profiles[model]["account"]
        if account_home is None and (profiles.get(model) or {}).get("account_home"):
            value["account_home"] = profiles[model]["account_home"]
        if channel is None and (profiles.get(model) or {}).get("channel"):
            value["channel"] = profiles[model]["channel"]
        if execution_host is None and (profiles.get(model) or {}).get("execution_host"):
            value["execution_host"] = profiles[model]["execution_host"]
        profiles[model] = value
        _atomic_write(path, profiles)
    return value


def _argv(profile, values, resume=False):
    if profile["provider"] == "custom":
        template = profile["resume_argv"] if resume else profile["argv"]
        if not template:
            raise ValueError(
                "adapter has no resume argv; completed progress will not be restarted"
            )
        result = []
        for part in template:
            for key, value in values.items():
                part = part.replace("{" + key + "}", str(value))
            result.append(part)
        return result
    exe = profile["executable"]
    model = profile["provider_model"]
    if profile["provider"] == "codex":
        common = (
            [exe, "exec"]
            + (["resume"] if resume else [])
            + [
                "--json",
                "--model",
                model,
                "-c",
                "model_reasoning_effort=" + json.dumps(values["effort"]),
            ]
        )
        return common + ([values["thread_id"]] if resume else []) + [values["prompt"]]
    if profile["provider"] == "antigravity":
        from .agy_probe import clamp_effort, model_effort

        # agy-headless, CLI flags; agy-effort, Reasoning effort.
        effort = "xhigh" if values["effort"] == "max" else values["effort"]
        effort = clamp_effort(effort, profile.get("efforts"))
        fixed_effort = model_effort(model)
        if fixed_effort is not None and fixed_effort != effort:
            raise ValueError(f"agy model {model!r} requires effort {fixed_effort!r}")
        return [
            exe,
            "-p",
            values["prompt"],
            "--output-format",
            "stream-json",
            "--model",
            model,
            "--effort",
            effort,
            "--dangerously-skip-permissions",
        ] + (["--conversation", values["thread_id"]] if resume else [])
    return [
        exe,
        "-p",
        values["prompt"],
        "--output-format",
        "stream-json",
        "--verbose",
        "--model",
        model,
        "--effort",
        values["effort"],
    ] + (["--resume", values["thread_id"]] if resume else [])


def _repair_legacy_classification(data_root, project_id, task_id, job):
    if not isinstance(job, dict) or not job.get("job_dir"):
        return None
    result_file = Path(job["job_dir"]) / "result.json"
    try:
        result = json.loads(result_file.read_text())
    except (OSError, ValueError):
        return None
    if result.get("failure_class") != "policy-review":
        return result
    from .retry_policy import classify, policy_refusal, provider_error_text

    evidence = "\n".join(
        str(result.get(key) or "")
        for key in ("output_tail", "terminal_failure", "reason")
    )
    log_file = Path(job["job_dir"]) / "output.jsonl"
    try:
        with log_file.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            stream.seek(max(0, stream.tell() - 8192))
            evidence += "\n" + stream.read().decode("utf-8", errors="replace")
    except OSError:
        pass
    evidence = provider_error_text(evidence)
    classified = classify(evidence)
    if classified.get("failure_class") == "policy-review" or policy_refusal(evidence):
        return result
    if classified.get("failure_class") not in {
        "authentication",
        "provider-config",
        "quota-exhausted",
        "rate-limit",
        "capacity",
        "gateway",
        "upstream-reset",
    }:
        return result
    corrected = {
        **result,
        **classified,
        "classification_correction": {
            "from": "policy-review",
            "to": classified["failure_class"],
            "basis": "original provider evidence reclassified; no strong policy signal",
            "corrected_at": datetime.now(UTC).isoformat(),
        },
    }
    _atomic_write(result_file, corrected)
    try:
        from .execution_outbox import change

        change(
            Path(data_root or default_data_root()),
            project_id,
            "dispatch.classification-corrected",
            task_id,
            job_id=job.get("job_id"),
            attempt_id=job.get("job_id"),
            scope_sha256=job.get("scope_sha256"),
            previous_class="policy-review",
            failure_class=classified["failure_class"],
        )
    except (OSError, ValueError, KeyError):
        corrected["metadata_warning"] = (
            "classification corrected locally; correction event is pending or unavailable"
        )
    return corrected


def clear_policy_review(
    root,
    *,
    data_root=None,
    project_id=None,
    task_id,
    job_id,
    reason,
    actor=None,
    controller=None,
    controller_token=None,
):
    """Record an audited human review that clears one false policy block."""

    registration = resolve_project(root, data_root)
    project_id = project_id or (registration or {}).get("project_id")
    if not project_id:
        raise ValueError("registered project root or project-id is required")
    if not isinstance(job_id, str) or not re.fullmatch(r"job-[0-9a-f]{16}", job_id):
        raise ValueError("job-id must identify one recorded worker job")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 2048:
        raise ValueError("policy-review clearance requires a bounded, nonempty reason")
    from .collaboration_registry import _ASSIGNEE_RE

    actor = actor or os.environ.get("CONTINUITY_ASSIGNEE") or "operator"
    if _ASSIGNEE_RE.fullmatch(actor) is None:
        raise ValueError("actor must be a stable assignee identity")
    data = Path(data_root or default_data_root())
    from .controller_lease import require

    require(
        data,
        project_id,
        controller or os.environ.get("CONTINUITY_CONTROLLER"),
        controller_token or os.environ.get("CONTINUITY_CONTROLLER_TOKEN"),
    )
    job_path = project_data_dir(data, project_id) / "worker-jobs" / job_id / "job.json"
    try:
        job = json.loads(job_path.read_text(encoding="utf-8"))
        result_path = job_path.with_name("result.json")
        result = json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("recorded worker job or result is unavailable") from exc
    if job.get("task_id") != task_id or job.get("project_id") != project_id:
        raise ValueError("job does not belong to the requested project/task")
    if result.get("failure_class") != "policy-review":
        correction = result.get("classification_correction") or {}
        if correction.get("to") == "operator-cleared":
            return {
                "status": "already-cleared",
                "project_id": project_id,
                "task_id": task_id,
                "job_id": job_id,
                "previous_failure_class": correction.get("from"),
                "failure_class": result.get("failure_class"),
                "correction": correction,
            }
        raise ValueError("worker job is not awaiting policy review")
    scope = job.get("scope_sha256")
    if not isinstance(scope, str) or not scope:
        raise ValueError("worker job has no scope binding; refusing an unaudited override")
    corrected_at = datetime.now(UTC).isoformat()
    correction = {
        "from": "policy-review",
        "to": "operator-cleared",
        "basis": "explicit human review of provider/HTTP evidence",
        "reason": reason.strip(),
        "actor": actor,
        "corrected_at": corrected_at,
        "job_id": job_id,
    }
    from .execution_outbox import change

    recorded = change(
        data,
        project_id,
        "dispatch.classification-corrected",
        task_id,
        event_id="policy-clear:" + job_id,
        job_id=job_id,
        attempt_id=job_id,
        scope_sha256=scope,
        previous_class="policy-review",
        failure_class="operator-cleared",
        reason=reason.strip(),
        corrected_by=actor,
    )
    if not recorded:
        raise ValueError("classification correction could not be journaled; no result was changed")
    corrected = {
        **result,
        "failure_class": "operator-cleared",
        "retryable": False,
        "resume_same_session": True,
        "requires_new_session": False,
        "classification_correction": correction,
        "manual_review": {
            "actor": actor,
            "reason": reason.strip(),
            "reviewed_at": corrected_at,
            "authority": "explicit controller/operator metadata; not provider authentication",
        },
    }
    _atomic_write(result_path, corrected)
    return {
        "status": "cleared",
        "project_id": project_id,
        "task_id": task_id,
        "job_id": job_id,
        "previous_failure_class": "policy-review",
        "failure_class": "operator-cleared",
        "correction": correction,
    }


def _compact_requirements(value):
    """A card's runtime declaration without the per-requirement hints."""
    if not isinstance(value, dict):
        return None
    return {key: value.get(key) for key in ("requires", "policy", "status", "action")}


def _job_history_path(data_root, project_id):
    return project_data_dir(data_root, project_id) / "worker-job-history.json"


def _record_job_history(job, status, result=None):
    result = result or {}
    path = _job_history_path(job["data_root"], job["project_id"])
    now = datetime.now(UTC).isoformat()
    terminal = {"completed", "failed", "interrupted", "blocked", "lost"}
    with _locked(path):
        try:
            from .json_stream import object_member, replace_object_member

            previous = object_member(path, job["job_id"]) if path.exists() else {}
            if previous is None:
                previous = {}
            if not isinstance(previous, dict):
                raise ValueError("worker job history is invalid")
        except (OSError, ValueError) as exc:
            raise ValueError("worker job history is unreadable") from exc
        if previous.get("status") in terminal and status not in terminal:
            return previous
        record = _job_history_record(job, status, result, previous, now)
        if path.exists() and replace_object_member(path, job["job_id"], record):
            return record
        try:
            rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        except (OSError, ValueError) as exc:
            raise ValueError("worker job history is unreadable") from exc
        previous = rows.get(job["job_id"], {})
        if previous.get("status") in terminal and status not in terminal:
            return previous
        record = _job_history_record(job, status, result, previous, now)
        rows[job["job_id"]] = record
        if len(rows) > MAX_JOB_HISTORY:
            ordered = sorted(
                rows.values(),
                key=lambda value: value.get("updated_at") or "",
                reverse=True,
            )[:MAX_JOB_HISTORY]
            rows = {value["job_id"]: value for value in ordered}
        _atomic_write(path, rows)
    return record


def _job_history_record(job, status, result, previous, now):
    record = {
        **previous,
        "job_id": job["job_id"],
        "task_id": job["task_id"],
        "model": job.get("model"),
        **(
            {"channel": job.get("channel") or previous.get("channel")}
            if (job.get("channel") or previous.get("channel"))
            else {}
        ),
        "assignee": job.get("assignee"),
        "status": status,
        "job_status": status,
        "dispatched_at": previous.get("dispatched_at")
        or job.get("dispatched_at")
        or now,
        "started_at": result.get("started_at") or previous.get("started_at"),
        "finished_at": result.get("finished_at") or previous.get("finished_at"),
        "exit_code": result.get("return_code", previous.get("exit_code")),
        "reason": result.get("reason", previous.get("reason")),
        "failure_class": result.get("failure_class", previous.get("failure_class")),
        "error_excerpt": result.get("error_excerpt", previous.get("error_excerpt")),
        "observed_cwd": result.get("observed_cwd", previous.get("observed_cwd")),
        "observed_head": result.get("observed_head", previous.get("observed_head")),
        "observed_branch": result.get("observed_branch", previous.get("observed_branch")),
        "updated_at": now,
    }
    # What the worker ran under: the latest sample, the post-start check and
    # the card's declaration (requires/policy/status/action, without hints).
    for key in ("runtime_env", "runtime_env_check", "kill_guard"):
        if result.get(key) is not None:
            record[key] = result[key]
        elif job.get(key) is not None:
            record[key] = job[key]
    requirements = _compact_requirements(
        job.get("runtime_requirements") or previous.get("runtime_requirements")
    )
    if requirements:
        record["runtime_requirements"] = requirements
    for key in (
        "job_dir",
        "thread_file",
        "report_file",
        "worktree",
        "branch",
        "commit",
        "attempt_id",
        "scope_sha256",
    ):
        if job.get(key) is not None:
            record[key] = job[key]
    if isinstance(result.get("usage"), dict):
        record["usage"] = result["usage"]
    if isinstance(result.get("reads"), dict):
        record["reads"] = result["reads"]
    if isinstance(result.get("behaviour"), dict):
        # Counts and the first warnings only; job.json keeps the whole record.
        record["behaviour"] = job_timeline.compact_behaviour(result["behaviour"])
    return record


def _update_indexed_job(index, task_id, job_id, fields):
    from .json_stream import object_member, replace_object_member

    with _locked(index):
        if not index.exists():
            return
        indexed = object_member(index, task_id)
        if not isinstance(indexed, dict) or indexed.get("job_id") != job_id:
            return
        updated = {**indexed, **fields}
        if replace_object_member(index, task_id, updated):
            return
        rows = json.loads(index.read_text(encoding="utf-8"))
        indexed = rows.get(task_id)
        if isinstance(indexed, dict) and indexed.get("job_id") == job_id:
            rows[task_id] = {**indexed, **fields}
            _atomic_write(index, rows)


def _history_job_for_task(data_root, project_id, task_id):
    from .json_stream import JSONStream, latest_object_with_member

    data = Path(data_root or default_data_root())
    root = project_data_dir(data, project_id)
    history_path = _job_history_path(data, project_id)
    latest = None
    try:
        used_fast_path, latest = latest_object_with_member(
            history_path,
            "task_id",
            task_id,
            ("updated_at", "finished_at", "dispatched_at"),
        )
        if not used_fast_path:
            latest_stamp = ""
            with JSONStream(history_path) as document:
                for _job_id in document.object_keys():
                    item = document.read_value()
                    if isinstance(item, dict) and item.get("task_id") == task_id:
                        stamp = str(
                            item.get("updated_at")
                            or item.get("finished_at")
                            or item.get("dispatched_at")
                            or ""
                        )
                        if latest is None or stamp >= latest_stamp:
                            latest = item
                            latest_stamp = stamp
                document.finish()
    except (OSError, ValueError, UnicodeError):
        return None
    if not isinstance(latest, dict):
        return None
    job_id = latest.get("job_id")
    if isinstance(job_id, str):
        job_dir = root / "worker-jobs" / job_id
        try:
            job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            job = {}
        if isinstance(job, dict):
            latest = {**job, **latest}
        latest.setdefault("job_dir", str(job_dir))
    return latest


def require_policy_clear(data_root, project_id, task_id, scope):
    """An older thread is not an escape from a newer refusal on this scope."""
    from . import dispatch_safety
    from .execution_outbox import directory as outbox_directory

    corrections = set()

    def stop(kind):
        label = (
            "a provider policy refusal"
            if kind == "policy-review"
            else "unverified provider output"
        )
        raise ValueError(
            f"this task scope has {label}; automatic fresh-session/provider replay is disabled; inspect the original attempt before resume or quota return"
        )

    for pending in outbox_directory().glob("*.json"):
        try:
            row = json.loads(pending.read_text())
        except (OSError, ValueError):
            continue
        if (
            row.get("event") == "dispatch.classification-corrected"
            and row.get("project_id") == project_id
            and row.get("task_id") == task_id
            and row.get("fields", {}).get("scope_sha256") == scope
        ):
            corrections.add(
                (task_id, row.get("fields", {}).get("job_id"), scope)
            )
        if (
            row.get("project_id") == project_id
            and row.get("task_id") == task_id
            and row.get("event")
            in {"dispatch.policy-stopped", "dispatch.review-required"}
            and (
                task_id,
                row.get("fields", {}).get("job_id"),
                scope,
            )
            not in corrections
            and Path(row.get("data_root", "")).resolve()
            == Path(data_root or default_data_root()).resolve()
            and row.get("fields", {}).get("scope_sha256") == scope
        ):
            stop(
                "policy-review"
                if row["event"] == "dispatch.policy-stopped"
                else "output-incomplete"
            )

    refused = dispatch_safety.blocked(data_root, project_id, task_id, scope)
    if refused is not None:
        event, job_id = refused
        if (task_id, job_id, scope) not in corrections:
            stop(
                "policy-review"
                if event == "dispatch.policy-stopped"
                else "output-incomplete"
            )


def _age_seconds(value, now=None):
    try:
        then = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0, round(((now or datetime.now(UTC)) - then).total_seconds()))


def _left_work(previous):
    """A run that never produced a session or a report has nothing to lose."""
    if not previous:
        return False
    for name in ("thread_file", "report_file"):
        try:
            if previous.get(name) and Path(previous[name]).stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def _jobs_never_changed_files(data_root, project_id, task_id):
    """True only when every recorded attempt reports zero changed files.

    An attempt without usage cannot prove that the card holds no work, so it
    keeps the fresh-start protection. Review cards are exempt by mode in the
    caller; this answers only the recorded-job part of the question.
    """
    path = _job_history_path(data_root, project_id)
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(rows, dict):
        return False
    mine = [
        row for row in rows.values()
        if isinstance(row, dict) and row.get("task_id") == task_id
    ]
    if not mine:
        return False
    for row in mine:
        usage = row.get("usage")
        if not isinstance(usage, dict) or usage.get("files_changed") != 0:
            return False
    return True


def _fresh_start_refusal(task, previous):
    if previous:
        what = (
            f"already has job {previous.get('job_id')} on {previous.get('model')} "
            f"(status {previous.get('job_status') or previous.get('status')})"
        )
    else:
        what = f"already has commit {task.get('commit')}"
    return (
        f"task {task['task_id']} {what}; a fresh start would drop that work. "
        "Continue it on another model with `worker handoff --to-model MODEL` (carries branch, HEAD, "
        "worktree, latest next_action, uncommitted changes and the last report), on the same model "
        "with `worker resume`, or pass --fresh to start over deliberately. If the commit is stale, "
        "clear it with `collaboration task update --clear-commit`; review cards and cards whose jobs "
        "never changed files start fresh without --fresh. No worker started."
    )


def _failed_updates_path(data_root, project_id):
    return project_data_dir(data_root, project_id) / "card-update-failures.json"


def _update_fields(args):
    """Names of the card fields a task-update call tried to change."""
    ignored = {
        "data_root", "project_id", "task_id", "actor", "root", "handler", "command",
        "controller_token", "force", "force_reason", "format", "remote",
    }
    return sorted(
        key
        for key, value in vars(args).items()
        if key not in ignored
        and not key.startswith(("collaboration_", "task_", "remote_", "global_"))
        and value not in (None, False, [], "")
    )


def failed_update_marker(data_root, project_id, task_id):
    """The unresolved failed update of a card, or None."""
    path = _failed_updates_path(Path(data_root or default_data_root()), project_id)
    try:
        value = json.loads(path.read_text(encoding="utf-8")).get(task_id)
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, dict) else None


def record_failed_update(data_root, project_id, task_id, fields, error):
    """Remember that the card was not changed as asked; the next success clears it."""
    path = _failed_updates_path(Path(data_root or default_data_root()), project_id)
    try:
        with _locked(path):
            try:
                rows = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
            except (OSError, ValueError):
                rows = {}
            rows[task_id] = {
                "fields": list(fields),
                "at": datetime.now(UTC).isoformat(),
                "error": str(error)[:300],
                **(
                    {"missing_argument": error.missing_argument}
                    if isinstance(getattr(error, "missing_argument", None), str)
                    else {}
                ),
            }
            _atomic_write(path, rows)
    except OSError:
        pass


def clear_failed_update(data_root, project_id, task_id):
    path = _failed_updates_path(Path(data_root or default_data_root()), project_id)
    if not path.exists():
        return
    try:
        with _locked(path):
            rows = json.loads(path.read_text(encoding="utf-8"))
            if rows.pop(task_id, None) is not None:
                _atomic_write(path, rows)
    except (OSError, ValueError):
        pass


WORKTREE_GATE = "worktree_required"
RUNTIME_GATE = "runtime_requirements"


def _git_checkout_facts(checkout):
    """(toplevel, git-dir, git-common-dir) of a Git working tree, else None.

    GIT_* variables of an enclosing hook must not answer for the card's path.
    """
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in {
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_COMMON_DIR",
            "GIT_PREFIX",
        }
    }
    try:
        completed = subprocess.run(
            [
                "git",
                "-C",
                str(checkout),
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
                "--git-dir",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(
            f"worktree {checkout} could not be inspected with git ({exc}); no worker started"
        ) from exc
    lines = completed.stdout.split("\n")
    if completed.returncode != 0 or len(lines) < 3 or not all(lines[:3]):
        return None
    return tuple(str(Path(line.strip()).resolve()) for line in lines[:3])


def _main_checkouts(data_root, project_id, registration):
    """Toplevels of the project's own checkouts: registered roots and integration root."""
    from .project_context import _load, _path

    candidates = list((registration or {}).get("repository_roots", []))
    candidates.append((registration or {}).get("control_root"))
    try:
        candidates.append(_load(_path(data_root, project_id))["integration"]["root"])
    except (OSError, ValueError, TypeError, KeyError):
        pass
    toplevels = set()
    inspected = set()
    for value in candidates:
        # The control root is usually also a registered repository root and
        # the integration root; ask git about each existing directory once.
        if not isinstance(value, str) or value in inspected:
            continue
        inspected.add(value)
        if Path(value).is_dir():
            facts = _git_checkout_facts(value)
            if facts is not None:
                toplevels.add(facts[0])
    return toplevels


def _branch_checkout(source, branch):
    """Path of the worktree that has refs/heads/<branch> checked out, or None."""
    listing = _git_text(source, "worktree", "list", "--porcelain", limit=64000)
    current = None
    for line in (listing or "").splitlines():
        if line.startswith("worktree "):
            current = line[len("worktree ") :].strip()
        elif current and line.strip() == f"branch refs/heads/{branch}":
            return str(Path(current).resolve())
    return None


def _task_update_command(task, project_id, target):
    return (
        f"continuity collaboration task update --project-id {project_id} "
        f"--task-id {task['task_id']} --worktree {target}"
    )


def _worktree_add_command(task, project_id, source):
    """(path, `git worktree add` command or None, card update command), or all None.

    The worktree is created from the project's own checkout beside it. A card
    branch that already has a linked worktree is reused rather than recreated;
    one checked out in the project checkout itself gets a worktree branch of
    its own, because Git refuses to check out a branch twice.
    """
    facts = _git_checkout_facts(source) if isinstance(source, str) else None
    if facts is None:
        return None, None, None
    branch = re.sub(r"^refs/heads/", "", task.get("branch") or "") or task["task_id"]
    checkout = _branch_checkout(source, branch)
    if checkout is not None and checkout != facts[0]:
        return checkout, None, _task_update_command(task, project_id, checkout)
    for suffix in ("", *(f"-{n}" for n in range(2, 22))):
        target = f"{source}.wt/{task['task_id']}{suffix}"
        if not Path(target).exists():
            break
    exists = _git_text(source, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    if checkout == facts[0]:
        add = f"git -C {source} worktree add {target} -b {branch}-{task['task_id']}"
    elif exists:
        add = f"git -C {source} worktree add {target} {branch}"
    else:
        add = f"git -C {source} worktree add {target} -b {branch}"
    return target, add, _task_update_command(task, project_id, target)


def _worktree_refusal(
    task, project_id, reason, problem, *, worktree, source, main_checkout=None
):
    """Refuse the dispatch with the commands that give the card a worktree."""
    lines = [
        f"cannot dispatch card {task['task_id']}: {problem}. The project worker "
        "checkout policy is isolated-worktree; no worker started."
    ]
    target, add, update = _worktree_add_command(task, project_id, source)
    details = {
        "failed_gate": WORKTREE_GATE,
        "reason": reason,
        "policy": "isolated-worktree",
        "worktree": worktree,
    }
    if main_checkout is not None:
        details["main_checkout"] = main_checkout
    if target is None:
        lines.append(
            f"The project checkout {source} is not a Git working tree, so no worktree "
            "can be created from it; point the card at a linked Git worktree of the "
            "repository the worker should change."
        )
    else:
        details.update(worktree_path=target, task_update_command=update)
        if add is None:
            lines.append(
                f"The card branch is already checked out in the linked worktree {target}; "
                "point the card at it:"
            )
        else:
            details["worktree_command"] = add
            lines.extend(
                [
                    "Create a worktree for this card and point the card at it:",
                    f"  {add}",
                ]
            )
        lines.append(f"  {update}")
    lines.append(
        "A project that does not need this isolation may allow any checkout with "
        "`continuity collaboration context-set --worker-checkout-policy any-checkout`."
    )
    raise CollaborationRegistryError("\n".join(lines), **details)


def _ensure_card_worktree(data, project_id, task, *, enabled, dry_run, actor):
    """Create the card's worktree (and run the project recipe) when it has none.

    Only under the isolated-worktree policy, and never for a resume or handoff,
    which must continue in the worktree that holds the earlier work. A preview
    only says what would be created.
    """
    from .project_context import worker_checkout_guard

    worktree = task.get("worktree")
    if not enabled or (worktree and Path(worktree).is_dir()):
        return None
    if worker_checkout_guard(data, project_id)["policy"] != "isolated-worktree":
        return None
    from .worktree_setup import WorktreeSetupError, create, planned_path

    if dry_run:
        try:
            target = planned_path(data, project_id, task)
        except WorktreeSetupError:
            return None
        return {"status": "will-create", "worktree": str(target)}
    try:
        value = create(data, project_id, task_id=task["task_id"], actor=actor)
    except WorktreeSetupError as exc:
        raise CollaborationRegistryError(
            f"cannot create a worktree for card {task['task_id']}: {exc}; no worker started",
            **{"failed_gate": WORKTREE_GATE, **exc.details},
        ) from exc
    if value["status"] == "setup-failed":
        failed = next(row for row in value["setup"] if row["status"] != "pass")
        raise CollaborationRegistryError(
            f"the worktree {value['worktree']} was created but its setup command failed: "
            f"{failed['command']} ({failed['status']}). Fix the recipe or the checkout and "
            f"dispatch again; the worktree is kept. Output tail:\n{failed['output_tail'][-1500:]}",
            failed_gate="worktree_setup",
            worktree=value["worktree"],
        )
    return {k: value[k] for k in ("status", "worktree", "branch", "seconds") if k in value}


def require_isolated_worktree(data_root, project_id, task, registration, *, root):
    """Refuse a worker launch outside a linked Git worktree (default project policy).

    A card without a worktree would run in the project checkout; a card whose
    worktree shares `git rev-parse --show-toplevel` with a registered root or
    the integration root names that checkout; any other directory that is not
    a linked worktree is the main working tree of some repository. Workers
    switch branches, so none of these may host one.
    """
    from .project_context import worker_checkout_guard

    if worker_checkout_guard(data_root, project_id)["policy"] != "isolated-worktree":
        return
    if registration is None:
        # A dispatch by project-id alone still knows the project's own checkout.
        registration = next(
            (p for p in list_projects(data_root) if p["project_id"] == project_id), {}
        )
    source = registration.get("control_root") or str(Path(root).resolve())
    worktree = task.get("worktree")
    if not worktree:
        _worktree_refusal(
            task,
            project_id,
            "worktree-unset",
            f"the card has no worktree, so the worker would run in the project checkout "
            f"{source} and could switch the branch you work on",
            worktree=None,
            source=source,
        )
    path = Path(worktree)
    if not path.is_dir():
        _worktree_refusal(
            task,
            project_id,
            "worktree-missing",
            f"the card worktree {worktree} does not exist",
            worktree=str(worktree),
            source=source,
        )
    facts = _git_checkout_facts(path)
    if facts is None:
        _worktree_refusal(
            task,
            project_id,
            "not-a-repository",
            f"the card worktree {worktree} is not a Git working tree",
            worktree=str(worktree),
            source=source,
        )
    toplevel, git_dir, common_dir = facts
    for checkout in _main_checkouts(data_root, project_id, registration):
        if toplevel == checkout:
            _worktree_refusal(
                task,
                project_id,
                "main-checkout",
                f"the card worktree {worktree} is the project checkout {checkout}; "
                "a worker there switches the branch you work on",
                worktree=str(worktree),
                source=checkout,
                main_checkout=checkout,
            )
    if git_dir == common_dir:
        _worktree_refusal(
            task,
            project_id,
            "not-a-worktree",
            f"the card worktree {worktree} is the main working tree of the Git "
            f"repository at {toplevel}, not a linked worktree",
            worktree=str(worktree),
            source=source,
        )


def _runtime_requirement_lines(preflight):
    """Each unmet requirement with what was observed, why, and how to fix it."""
    lines = []
    for row in preflight["unmet"]:
        lines.append(
            f"  - {row['requirement']}: {row['observed']}. Expected: {row['expected']}."
        )
        lines.append("    Likely causes:")
        lines.extend(f"      * {cause}" for cause in row["causes"])
        lines.append("    Fixes:")
        lines.extend(f"      * {fix}" for fix in row["fixes"])
    for name in preflight["unknown"]:
        lines.append(
            f"  - {name}: cannot be verified on this platform; recorded as unknown"
        )
    return lines


def _runtime_observation(preflight):
    return runtime_env.summary(preflight["launch_runtime_env"])


def _runtime_warning_lines(task_id, preflight):
    if preflight["action"] == "ignored":
        head = (
            f"WARNING: card {task_id} declares runtime requirements this launch does not "
            "meet; --ignore-runtime-requirements was given, so the worker starts and "
            "the override is recorded on the job:"
        )
    else:
        head = (
            f"WARNING: card {task_id} declares runtime requirements this launch does not "
            "meet; the worker starts anyway (policy warn) and the job records it:"
        )
    lines = [
        head,
        *_runtime_requirement_lines(preflight),
        f"  Observed in the launching process: {_runtime_observation(preflight)}",
        "  The worker process is sampled again after it starts; `continuity worker jobs` "
        "and `continuity worker report` show both samples.",
    ]
    if preflight["action"] == "warn":
        lines.append(
            "  Fix the launch as above, or pass --ignore-runtime-requirements to accept "
            "it for this dispatch."
        )
    return lines


def _runtime_refusal(task, project_id, preflight):
    """Refuse the dispatch with the rule, what was observed and the ways forward."""
    relax = (
        f"continuity collaboration task update --project-id {project_id} "
        f"--task-id {task['task_id']} --requires-policy warn"
    )
    override = (
        f"continuity dispatch --project-id {project_id} --task-id {task['task_id']} "
        "... --ignore-runtime-requirements"
    )
    lines = [
        f"cannot dispatch card {task['task_id']}: its runtime requirements are not met "
        "by this launch and the requirement policy is reject; no worker started.",
        *_runtime_requirement_lines(preflight),
        f"  Observed in the launching process: {_runtime_observation(preflight)}",
        "Fix the launch as above, or relax the gate:",
        f"  {relax}",
        "  continuity collaboration context-set --project-id "
        f"{project_id} --integration-root ROOT --worker-requirements-policy warn"
        "   (project-wide)",
        f"  {override}   (this launch only; recorded on the job)",
    ]
    raise CollaborationRegistryError(
        "\n".join(lines),
        failed_gate=RUNTIME_GATE,
        reason="runtime-requirements-unmet",
        requires=list(preflight["requires"]),
        unmet=[row["requirement"] for row in preflight["unmet"]],
        policy=preflight["policy"],
        launch_runtime_env=preflight["launch_runtime_env"],
        task_update_command=relax,
        dispatch_command=override,
    )


def require_runtime_env(data, project_id, task, ledger, *, dry_run, ignore):
    """Check the launching process against the card's declared requirements.

    The worker inherits the launcher's scheduling class, nice value, credentials
    and cgroup, so the launcher is sampled before anything starts. The card's
    --requires-policy overrides the project's --worker-requirements-policy
    (warn by default). An unmet requirement warns on stderr and in the change
    feed, or refuses; --ignore-runtime-requirements starts the worker anyway and
    records the override. A requirement that cannot be verified is only noted.
    """
    from .execution_outbox import change
    from .project_context import worker_requirements_guard

    declared = (
        ledger.get("task_details", {}).get(task["task_id"], {}).get("runtime_requirements")
        or {}
    )
    project_policy = worker_requirements_guard(data, project_id)["policy"]
    policy = declared.get("policy") or project_policy
    preflight = runtime_env.preflight(
        declared.get("requires") or [], policy=policy, ignore=ignore
    )
    names = [row["requirement"] for row in preflight["unmet"]]
    if preflight["action"] == "reject":
        if not dry_run:
            change(
                data,
                project_id,
                "dispatch.runtime-env-refused",
                task["task_id"],
                gate=RUNTIME_GATE,
                requires=preflight["requires"],
                unmet=names,
                policy=policy,
                runtime_env=preflight["launch_runtime_env"],
            )
        _runtime_refusal(task, project_id, preflight)
    if preflight["action"] in {"warn", "ignored"}:
        if not dry_run:
            change(
                data,
                project_id,
                "dispatch.runtime-env-warning"
                if preflight["action"] == "warn"
                else "dispatch.runtime-env-override",
                task["task_id"],
                requires=preflight["requires"],
                unmet=names,
                policy=policy,
                runtime_env=preflight["launch_runtime_env"],
                hints=preflight["unmet"],
            )
        print(
            "\n".join(_runtime_warning_lines(task["task_id"], preflight)),
            file=sys.stderr,
        )
    elif preflight["unknown"]:
        print(
            f"NOTE: card {task['task_id']} declares {', '.join(preflight['unknown'])}, "
            "which cannot be verified on this platform; the job records it as unknown.",
            file=sys.stderr,
        )
    return preflight


EMPTY_ROUND_GATE = "empty_rounds"
EMPTY_ROUND_THRESHOLD = 2
# Attempts the provider or the route stopped before the worker could work are not
# rounds: they neither count as empty nor break a run of empty rounds.
NOT_WORKER_ROUNDS = frozenset(
    {
        "quota-exhausted",
        "rate-limit",
        "gateway",
        "capacity",
        "authentication",
        "provider-config",
        "upstream-reset",
        "policy-review",
        "stopped",
    }
)
ROUND_NUMBERS_LIMIT = 256
ROUND_FILES_LIMIT = 128
# Digits that are not measurements: git object ids, ISO dates and the stamps
# report_final puts in file names.
_REPORT_NOISE = re.compile(
    r"\b[0-9a-f]{7,40}\b"
    r"|\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\b\d{8}T\d{6}Z\b"
)
_REPORT_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_REPORT_FILE = re.compile(
    r"(?<![\w.-])[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+)*\.[A-Za-z0-9]{2,8}(?![\w-])"
)


def _report_evidence(text):
    """(sorted unique numbers, sorted unique file references) a report names.

    Hashes, dates and timestamps are removed first, so a report that only
    restates the same measurements with a new HEAD or a new stamp compares
    equal to the one before it.
    """
    cleaned = _REPORT_NOISE.sub(" ", text or "")
    numbers = sorted(set(_REPORT_NUMBER.findall(cleaned)))[:ROUND_NUMBERS_LIMIT]
    files = sorted(set(_REPORT_FILE.findall(cleaned)))[:ROUND_FILES_LIMIT]
    return numbers, files


def _round_snapshot(worktree, ledger, task):
    """What the worktree and the card show before an attempt starts.

    The empty-round guard compares this with the next attempt's start (or
    the present, for the latest attempt) to tell what one attempt produced.
    """
    details = ledger.get("task_details", {}).get(task["task_id"], {}) or {}
    report = details.get("report") if isinstance(details.get("report"), dict) else {}
    records = details.get("verification_records")
    text = "\n\n".join(
        part
        for part in ((report or {}).get("text"), task.get("verification"))
        if isinstance(part, str)
    )
    numbers, files = _report_evidence(text)
    return {
        "head": _git_text(worktree, "rev-parse", "--verify", "HEAD^{commit}", limit=64)
        or None,
        "report_sha256": (report or {}).get("sha256"),
        "card_status": task.get("status"),
        "verification_records": len(records) if isinstance(records, list) else 0,
        "report_numbers": numbers,
        "evidence_files": files,
    }


def _commits_between(checkout, start, end):
    """Commits in `end` that are not in `start`; None when either is unknown."""
    if not checkout or not start or not end:
        return None
    count = _git_text(checkout, "rev-list", "--count", f"{start}..{end}", limit=32)
    return int(count) if count and count.isdigit() else None


def _ended_attempts(data, project_id, task_id, previous):
    """Job documents of a card's ended attempts, oldest first.

    The bounded job history names the attempts; each job document supplies
    the start snapshot the guard needs. Attempts still in flight are left out.
    """
    rows = {}
    try:
        history = json.loads(
            _job_history_path(data, project_id).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        history = {}
    for job_id, row in history.items() if isinstance(history, dict) else []:
        if isinstance(row, dict) and row.get("task_id") == task_id:
            rows[job_id] = row
    if isinstance(previous, dict) and previous.get("job_id"):
        rows.setdefault(previous["job_id"], previous)
    ordered = sorted(
        rows.items(),
        key=lambda item: (str(item[1].get("dispatched_at") or ""), item[0]),
    )
    jobs = []
    for job_id, row in ordered:
        if row.get("status") in {None, "dispatched", "running", "preview"}:
            continue
        if row.get("failure_class") in NOT_WORKER_ROUNDS:
            continue
        try:
            job = json.loads(
                (project_data_dir(data, project_id) / "worker-jobs" / job_id / "job.json")
                .read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            continue
        jobs.append({**job, "job_id": job_id, "status": row.get("status")})
    return jobs


def _round_assessment(job, end):
    """What one ended attempt added between its start snapshot and `end`."""
    row = {
        "job_id": job.get("job_id"),
        "status": job.get("status"),
        "started_at": job.get("dispatched_at"),
    }
    start = job.get("round_start")
    end = end or {}
    if not isinstance(start, dict) or not start:
        return {**row, "judged": False, "empty": False}
    new_numbers = sorted(
        set(end.get("report_numbers") or []) - set(start.get("report_numbers") or [])
    )
    new_files = sorted(
        set(end.get("evidence_files") or []) - set(start.get("evidence_files") or [])
    )
    records = (end.get("verification_records") or 0) - (
        start.get("verification_records") or 0
    )
    commits = _commits_between(job.get("worktree"), start.get("head"), end.get("head"))
    return {
        **row,
        "judged": True,
        "start_head": start.get("head"),
        "end_head": end.get("head"),
        "commits": commits,
        "new_verification_records": max(0, records),
        "new_report_numbers": len(new_numbers),
        "new_evidence_files": len(new_files),
        # Unknown commits (a missing worktree or a rewritten history) never
        # count as an empty round.
        "empty": commits == 0 and records <= 0 and not new_numbers and not new_files,
    }


def round_assessments(data, project_id, task, previous, *, live):
    """Judge the latest ended attempts of a card against what followed them.

    Attempt N is judged by the difference between its own start snapshot and
    the start of attempt N+1; the latest attempt is judged against the
    present. Only the attempts the guard needs are judged.
    """
    jobs = _ended_attempts(data, project_id, task["task_id"], previous)[
        -EMPTY_ROUND_THRESHOLD:
    ]
    rounds = []
    for position, job in enumerate(jobs):
        end = jobs[position + 1].get("round_start") if position + 1 < len(jobs) else live
        rounds.append(_round_assessment(job, end))
    return rounds


def _empty_round_refusal(task, project_id, rounds, *, data):
    """Refuse the resume with the rule, its basis and the ways forward."""
    lines = [
        f"cannot resume card {task['task_id']}: its last {len(rounds)} ended attempts "
        "produced no new commits and no new evidence, so the empty-round guard "
        "refuses to start another attempt on the same session.",
        "An attempt is empty when, between its start and the start of the next "
        "attempt (or now, for the latest one), the worktree HEAD gained no commits, "
        "the card gained no verification record, and its report named no number or "
        "evidence file it had not named before. Basis:",
    ]
    for row in rounds:
        lines.append(
            f"  {row['job_id']} ({row['status']}, started {row['started_at']}): "
            f"commits {row['commits']}, verification records "
            f"{row['new_verification_records']}, new report numbers "
            f"{row['new_report_numbers']}, new evidence files {row['new_evidence_files']}"
        )
    try:
        profiles = json.loads((Path(data) / "executor-adapters.json").read_text())
    except (OSError, ValueError):
        profiles = {}
    models = ", ".join(sorted(profiles)) or "none configured"
    lines += [
        "Change the approach (update the card, then resume with --force) or the "
        "model (handoff); no worker started:",
        f"  continuity collaboration task update --project-id {project_id} "
        f"--task-id {task['task_id']} --next-action '<a concrete different step>'",
        f"  continuity worker resume --project-id {project_id} --task-id {task['task_id']} "
        "--force --force-reason '<why this attempt differs>'",
        f"  continuity worker handoff --project-id {project_id} --task-id {task['task_id']} "
        f"--to-model MODEL --continuation '<what to do differently>'  (configured: {models})",
        "A forced resume records its reason in the change feed.",
    ]
    raise CollaborationRegistryError(
        "\n".join(lines),
        failed_gate=EMPTY_ROUND_GATE,
        reason="two-empty-rounds",
        rounds=rounds,
        empty_rounds=len(rounds),
        threshold=EMPTY_ROUND_THRESHOLD,
        handoff_command=(
            f"continuity worker handoff --project-id {project_id} "
            f"--task-id {task['task_id']} --to-model MODEL"
        ),
        resume_command=(
            f"continuity worker resume --project-id {project_id} "
            f"--task-id {task['task_id']} --force --force-reason REASON"
        ),
        configured_models=sorted(profiles),
    )


def require_round_progress(
    data, project_id, task, previous, *, live, force=False, force_reason=None, dry_run=False
):
    """Refuse a resume after two ended attempts without commits or new evidence.

    A round that ends with the same HEAD and the same evidence as the one
    before it is a session spinning in place; a third attempt on it is only
    started when the caller forces it with a recorded reason. Attempts that
    started before start snapshots were recorded are not judged.
    """
    from .execution_outbox import change

    if force and (not isinstance(force_reason, str) or not force_reason.strip()):
        raise CollaborationRegistryError(
            "--force requires a recorded --force-reason",
            failed_gate=EMPTY_ROUND_GATE,
            reason="force-reason-missing",
        )
    rounds = round_assessments(data, project_id, task, previous, live=live)
    assessment = {"rounds": rounds, "threshold": EMPTY_ROUND_THRESHOLD}
    latest = rounds[-EMPTY_ROUND_THRESHOLD:]
    if not (
        len(latest) == EMPTY_ROUND_THRESHOLD and all(row.get("empty") for row in latest)
    ):
        return assessment
    if not force:
        if not dry_run:
            change(
                data,
                project_id,
                "dispatch.resume-refused",
                task["task_id"],
                gate=EMPTY_ROUND_GATE,
                previous_job=(previous or {}).get("job_id"),
                rounds=latest,
            )
        _empty_round_refusal(task, project_id, latest, data=data)
    if not dry_run:
        change(
            data,
            project_id,
            "dispatch.resume-forced",
            task["task_id"],
            gate=EMPTY_ROUND_GATE,
            previous_job=(previous or {}).get("job_id"),
            force_reason=force_reason.strip(),
            rounds=latest,
        )
    return {
        **assessment,
        "forced": True,
        "force_reason": force_reason.strip(),
    }


def dispatch(
    root,
    *,
    data_root=None,
    project_id=None,
    task_id,
    model=None,
    effort=None,
    assignee=None,
    dry_run=False,
    background=False,
    resume=False,
    continuation=DEFAULT_CONTINUATION,
    retry=0,
    controller=None,
    audience="worker",
    fallback_models=(),
    handoff=None,
    resume_job=None,
    timeout_seconds=None,
    idle_timeout_seconds=None,
    controller_token=None,
    _replace_job_id=None,
    reassign=False,
    reassign_actor=None,
    rate_limit_retries=None,
    rate_limit_backoff_seconds=None,
    auto_resume_attempts=None,
    auto_resume_backoff_seconds=None,
    fresh=False,
    ignore_failed_update=False,
    cross_family_on_policy_review=False,
    force=False,
    force_reason=None,
    ignore_runtime_requirements=False,
    verify=None,
    create_worktree=True,
    batch=None,
):
    from .collaboration_workflow import prompt

    if force and not (resume or fresh):
        raise ValueError(
            "--force applies to worker resume only (or to a --fresh dispatch past "
            "the verify-failures gate); no worker started"
        )
    for name, value, upper in (
        ("rate_limit_retries", rate_limit_retries, 10),
        ("rate_limit_backoff_seconds", rate_limit_backoff_seconds, 600),
        ("auto_resume_attempts", auto_resume_attempts, 10),
        ("auto_resume_backoff_seconds", auto_resume_backoff_seconds, 3600),
    ):
        if value is not None and (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or not 0 <= value <= upper
        ):
            raise ValueError(f"{name} must be between 0 and {upper}")
    # A known project id names its registration; resolving the root would only
    # add git calls (and could name another project for a nested checkout).
    registration = (
        next((p for p in list_projects(data_root) if p["project_id"] == project_id), None)
        if project_id
        else resolve_project(root, data_root)
    )
    project_id = project_id or (registration or {}).get("project_id")
    if not project_id:
        raise ValueError("registered project root or project-id is required")
    data = Path(data_root or default_data_root())
    from .disk_headroom import require as require_disk_headroom

    work_root = data / "work"
    require_disk_headroom(work_root if work_root.exists() else data, data, project_id)
    ledger = _load_ledger(data, project_id)
    task = next((t for t in ledger["tasks"] if t["task_id"] == task_id), None)
    if task is None:
        raise ValueError("task_id does not exist")
    body = ledger.get("task_details", {}).get(task_id, {}).get("body")
    if not isinstance(body, str) or not body.strip():
        raise ValueError(
            "task body is empty; set task update --body before assembling a worker prompt"
        )
    if not resume:
        from .collaboration_registry import dependencies_ready

        if not dependencies_ready(task, ledger):
            raise ValueError(
                "task dependencies are not complete; wait for dependency cards to be completed or merged before dispatch"
            )
    worktree_setup = _ensure_card_worktree(
        data, project_id, task, enabled=create_worktree and not resume and handoff is None,
        dry_run=dry_run, actor=assignee or controller or os.environ.get("CONTINUITY_ASSIGNEE"),
    )
    if worktree_setup and worktree_setup["status"] != "will-create":
        ledger = _load_ledger(data, project_id)
        task = next(t for t in ledger["tasks"] if t["task_id"] == task_id)
    # Previews report it too, so a dispatcher sees it before launch; applies to
    # resume and handoff, which run in the same card worktree.
    if not (worktree_setup and worktree_setup["status"] == "will-create"):
        require_isolated_worktree(data, project_id, task, registration, root=root)
    directory = project_data_dir(data, project_id)
    index = directory / "worker-jobs.json"
    previous = _indexed_job(data, project_id, task_id)
    if resume_job:
        if not resume or not re.fullmatch(r"job-[0-9a-f]{16}", resume_job):
            raise ValueError(
                "resume-job must identify a recorded job and requires resume"
            )
        previous = json.loads(
            (directory / "worker-jobs" / resume_job / "job.json").read_text()
        )
        if (
            previous.get("task_id") != task_id
            or previous.get("project_id") != project_id
        ):
            raise ValueError("resume job belongs to a different task/project")
    if previous:
        _repair_legacy_classification(data, project_id, task_id, previous)
    if resume and not previous:
        raise ValueError("no recorded run exists for this task")
    failed_update = failed_update_marker(data, project_id, task_id)
    if (
        failed_update
        and not dry_run
        and not ignore_failed_update
        and not reassign
    ):
        missing = failed_update.get("missing_argument")
        fix = (
            f"pass {missing} to the update (the update itself named that flag)"
            if isinstance(missing, str) and missing
            else "fix the reported error and repeat that update"
        )
        raise ValueError(
            "the last update of this card failed, so the card may still hold old "
            f"instructions (failed fields: {', '.join(failed_update['fields']) or 'unknown'} "
            f"at {failed_update['at']}: {failed_update['error']}). To fix it, {fix}, or "
            "pass --ignore-failed-update to dispatch anyway; a successful update or a "
            "dispatch with --reassign clears this marker. Check the effective next_action "
            "with collaboration task show; no worker started."
        )
    if cross_family_on_policy_review and task.get("mode") != "review":
        raise ValueError(
            "cross-family reassignment after a policy-review applies to review-mode cards only"
        )
    if resume:
        if model and model != previous["model"]:
            raise ValueError(
                "resume must use the recorded adapter; use an explicit handoff for another model"
            )
        model = model or previous["model"]
        result_file = Path(previous["job_dir"]) / "result.json"
        if (
            result_file.exists()
            and json.loads(result_file.read_text()).get("failure_class")
            == "policy-review"
        ):
            raise ValueError(
                "previous session received a provider policy refusal; blind resume is disabled. Review the legitimate scope and provider feedback before further action."
            )
    if not model:
        raise ValueError("select a model explicitly or use collaboration recommend")
    profiles_path = data / "executor-adapters.json"
    profiles = json.loads(profiles_path.read_text()) if profiles_path.exists() else {}
    if model == "auto":
        from .executor_routing import for_task, _model_alias

        recommended = for_task(data, project_id, task_id)["candidates"]
        names = [
            name
            for alias in recommended
            for name in profiles
            if _model_alias(name) == alias
        ]
        from .dispatch_health import is_available as health_available
        from .subscription_quota import automatic_available

        names = [
            n
            for n in names
            if automatic_available(data, project_id, n, profile=profiles[n])
            and health_available(
                data,
                project_id,
                profiles[n].get("execution_origin"),
                n,
                account=profiles[n].get("account"),
            )
        ]
        from .model_constraints import effective as effective_constraints

        constraints_auto = effective_constraints(ledger.get("task_details", {}).get(task_id, {}))
        if constraints_auto:
            from .model_constraints import allowed as model_allowed, preferred

            names = [n for n in names if model_allowed(constraints_auto, profiles, n)]
            names = preferred(constraints_auto, profiles, names)
        from .account_pool import pacing as account_pacing

        pace = {
            name: account_pacing(data, project_id, name, profiles[name])
            for name in names
        }
        names = [name for name in names if pace[name]["eligible"]]
        names.sort(
            key=lambda name: (
                pace[name]["headroom"] is not None,
                pace[name]["headroom"] if pace[name]["headroom"] is not None else float("-inf"),
            ),
            reverse=True,
        )
        if not names:
            raise ValueError("no configured adapter is available within its account pacing rule")
        from .channel_capacity import has_capacity

        with_capacity = [
            n
            for n in names
            if has_capacity(
                data,
                project_id,
                profiles[n],
                exclude=(project_id, task_id) if _replace_job_id else (None, None),
            )
        ]
        if with_capacity:
            names = with_capacity
        model = names[0]
        fallback_models = tuple(fallback_models) or tuple(names[1:])
    from . import model_constraints

    constraints = model_constraints.effective(ledger.get("task_details", {}).get(task_id, {}))
    explicit_fallbacks = bool(fallback_models)
    if not fallback_models and not handoff:
        from .worker_policy import fallback_candidates

        fallback_models = tuple(
            fallback_candidates(data, project_id, model)
        )
    if constraints:
        # Auto-selected and policy fallbacks silently skip disallowed models;
        # one the caller named explicitly is an error that lists the choices.
        if explicit_fallbacks:
            for name in fallback_models:
                model_constraints.require(constraints, profiles, name, task_id)
        else:
            fallback_models = tuple(
                model_constraints.preferred(
                    constraints,
                    profiles,
                    [n for n in fallback_models if model_constraints.allowed(constraints, profiles, n)],
                )
            )
        if model in profiles:
            model_constraints.require(constraints, profiles, model, task_id)
    model_preference = (
        model_constraints.preference_warning(constraints, profiles, model, task_id)
        if constraints and model in profiles
        else None
    )
    if (
        not isinstance(fallback_models, (list, tuple))
        or len(fallback_models) > 5
        or any(not isinstance(v, str) or v not in profiles for v in fallback_models)
        or len(set((model, *fallback_models))) != len(fallback_models) + 1
    ):
        raise ValueError(
            "fallback models must be at most five distinct configured adapters"
        )
    if model not in profiles:
        raise ValueError(
            "model adapter is not configured; use continuity worker configure"
        )
    profile = profiles[model]
    from .runtime_origin import require_local

    if not profile.get("execution_origin"):
        raise ValueError(
            "adapter has no host/profile binding; reconfigure it on its owning machine rather than migrating private state"
        )
    require_local(
        profile["execution_origin"],
        profile.get("profile_provider", profile["provider"]),
    )
    if resume:
        if not previous.get("execution_origin"):
            raise ValueError(
                "session has no host/profile binding; do not reuse an unscoped or migrated thread"
            )
        require_local(
            previous["execution_origin"],
            profile.get("profile_provider", profile["provider"]),
        )
    from .executor_routing import _model_alias

    if effort is None and not resume and profile["provider"] == "antigravity":
        from .agy_probe import model_effort

        effort = model_effort(profile["provider_model"])
    if effort is None:
        effort = (
            previous.get("effort", "high")
            if resume
            else "max"
            if _model_alias(model) in {"glm", "glm-flash"}
            else "high"
        )
    if not isinstance(effort, str) or not re.fullmatch(
        r"[A-Za-z][A-Za-z0-9_-]{0,31}", effort
    ):
        raise ValueError(
            "effort must be a provider effort name (1–32 letters, digits, underscores or hyphens)"
        )
    budgets = {}
    for key, supplied, default, legacy in (
        (
            "timeout_seconds",
            timeout_seconds,
            DEFAULT_TIMEOUT_SECONDS,
            LEGACY_TIMEOUT_SECONDS,
        ),
        (
            "idle_timeout_seconds",
            idle_timeout_seconds,
            DEFAULT_IDLE_TIMEOUT_SECONDS,
            LEGACY_IDLE_TIMEOUT_SECONDS,
        ),
    ):
        value = (
            supplied
            if supplied is not None
            else previous.get(key, legacy)
            if resume
            else default
        )
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError("worker timeouts must be finite positive seconds")
        budgets[key] = value
    actor = (
        assignee
        or ("worker-" + model if reassign else task.get("assignee"))
        or ("worker-" + model)
    )
    from .collaboration_registry import update_task

    from .delivery_records import scope_hash

    require_policy_clear(
        data,
        project_id,
        task_id,
        scope_hash(task, body),
    )
    # Runs after the policy gate, whose message is the more specific one.
    if (
        not resume
        and not handoff
        and not fresh
        and (task.get("commit") or _left_work(previous))
        and task.get("mode") != "review"
        and not _jobs_never_changed_files(data, project_id, task_id)
    ):
        raise ValueError(_fresh_start_refusal(task, previous))
    recorded = ledger.get("execution_bindings", {}).get(task_id, {})
    recorded_model = (
        recorded.get("model") if recorded.get("assignee") == actor else None
    )
    known_models = {"sol", "sonnet", "grok", "glm", "astra", "opus"}

    def model_identity(name):
        normalized = _model_alias(name)
        if normalized not in known_models:
            normalized = _model_alias(
                profiles.get(name, {}).get("provider_model", name)
            )
        return normalized

    assigned_model = (
        model_identity(recorded_model) if recorded_model else _model_alias(actor)
    )
    target_model = model_identity(model)
    mismatch = task.get("assignee") not in (None, actor) or (
        (recorded_model is not None or assigned_model in known_models)
        and assigned_model != target_model
    )
    # Explicit in-process handoffs come from the approved quota/fallback path;
    # ordinary CLI dispatch cannot silently manufacture this continuation.
    authorized_handoff = bool(handoff)
    controller = (
        controller
        or os.environ.get("CONTINUITY_CONTROLLER")
        or os.environ.get("CONTINUITY_ASSIGNEE")
        or os.environ.get("CODEX_THREAD_ID")
        or "operator"
    )
    if mismatch and not reassign and not authorized_handoff:
        raise ValueError(
            "dispatch executor/model conflicts with the card assignment; no worker started. "
            "Update the card first, or use --reassign --assignee <executor> --actor <your-stable-identity>."
        )
    # --verify replaces the integration policy's commands for this job. It is a
    # controller decision, so it needs the controller lease like --reassign; a
    # resume without --verify reuses the commands recorded on the previous job.
    from . import dispatcher_verify

    verify_commands = dispatcher_verify.parse_verify(verify) if verify else []
    if verify_commands:
        from .controller_lease import require

        require(data, project_id, controller, controller_token)
    elif resume:
        verify_commands = list(previous.get("verify") or [])
    # What the card shows before this attempt; the empty-round guard judges an
    # attempt by the distance from its own start to the next one (or now).
    # Runs after the checks that need no subprocess (the assignment check
    # above) and before the card or a job is changed.
    round_start = None
    round_check = None
    if resume:
        round_start = _round_snapshot(task.get("worktree") or str(root), ledger, task)
        round_check = require_round_progress(
            data,
            project_id,
            task,
            previous,
            live=round_start,
            force=force,
            force_reason=force_reason,
            dry_run=dry_run,
        )
    # VI-5: three dispatcher verifications failing at three commits return the
    # card to a person. Runs after the empty-round guard so its refusal and its
    # --force-reason check come first on a resume; handoffs stay open as the
    # other way forward, like that guard.
    verify_failures = (
        None
        if handoff
        else dispatcher_verify.require_commit_progress(
            data,
            project_id,
            task,
            force=force,
            force_reason=force_reason,
            dry_run=dry_run,
            ledger=ledger,
        )
    )
    if reassign:
        if dry_run:
            raise ValueError(
                "--reassign mutates a card; update it explicitly before a dry-run"
            )
        from .controller_lease import require

        require(data, project_id, controller, controller_token)
        task = update_task(
            data,
            project_id=project_id,
            task_id=task_id,
            assignee=actor,
            actor=reassign_actor or controller,
            controller_token=controller_token,
            force_reason=(
                f"explicit model handoff from {handoff['from_model']} to {handoff['to_model']}: {handoff['reason']}"
                if authorized_handoff and handoff.get("kind") == "model-handoff"
                else "explicit project fallback policy selected a new worker after transient retry exhaustion"
                if authorized_handoff
                else "dispatch --reassign selected a new worker after controller review"
            ),
            force=authorized_handoff,
        )
        clear_failed_update(data, project_id, task_id)
        ledger["tasks"] = [
            task if item["task_id"] == task_id else item for item in ledger["tasks"]
        ]
    if round_start is None:
        # A new attempt only records where it starts; a failed reassignment
        # above has already refused it without starting a subprocess.
        round_start = _round_snapshot(task.get("worktree") or str(root), ledger, task)
    effective_batch = batch
    if effective_batch is not None and not dry_run:
        from .collaboration_registry import update_task as update_card

        update_card(
            data,
            project_id=project_id,
            task_id=task_id,
            batch=effective_batch,
            actor=assignee or controller or os.environ.get("CONTINUITY_ASSIGNEE"),
        )
        ledger = _load_ledger(data, project_id)
        task = next(item for item in ledger["tasks"] if item["task_id"] == task_id)
    from .worker_board import card_batch

    effective_batch = effective_batch or card_batch(
        (ledger.get("task_details") or {}).get(task_id) or {}
    )
    assembled = prompt(
        data,
        project_id=project_id,
        task_id=task_id,
        assignee=actor,
        controller=controller,
        audience=audience,
        ledger=ledger,
    )
    require_policy_clear(data, project_id, task_id, assembled["scope_sha256"])
    if previous and not resume:
        last_result = Path(previous["job_dir"]) / "result.json"
        if (
            last_result.exists()
            and json.loads(last_result.read_text()).get("failure_class")
            == "policy-review"
            and previous.get("scope_sha256") == assembled["scope_sha256"]
        ):
            raise ValueError(
                "this unchanged task received a provider policy refusal; automatic fresh-session/provider replay is disabled. Review the authorized scope and provider feedback first."
            )
    # Runs after the other gates so a dispatch that cannot start anyway is not
    # also warned; the preview carries it, so a dispatcher sees it before launch.
    runtime_check = require_runtime_env(
        data,
        project_id,
        task,
        ledger,
        dry_run=dry_run,
        ignore=ignore_runtime_requirements,
    )
    job_id = "job-" + uuid.uuid4().hex[:16]
    jobdir = directory / "worker-jobs" / job_id
    thread = ""
    if resume:
        thread = Path(previous["thread_file"]).read_text(encoding="utf-8").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", thread):
            raise ValueError("recorded thread id is invalid")
    continuation_text = continuation
    if resume:
        from .worker_amendments import continuation_block

        amendments = continuation_block(data, project_id, task_id)
        if amendments:
            continuation_text = (
                continuation.rstrip() + "\n\n" + amendments
            )
    values = {
        "prompt": continuation_text if resume else assembled["prompt"],
        "prompt_file": str(jobdir / "prompt.txt"),
        "report_file": str(jobdir / "report.md"),
        "thread_file": str(jobdir / "thread"),
        "thread_id": thread,
        "model": profile["provider_model"],
        "effort": effort,
        **budgets,
    }
    if not dry_run and any(
        "{git_author_" in str(part)
        for part in (profile.get("argv") or []) + (profile.get("resume_argv") or [])
    ):
        # An adapter that runs the agent elsewhere forwards the identity
        # itself; everything else gets it from the runner (_job_identity).
        from .commit_identity import expected as expected_identity

        identity = expected_identity(data, project_id)
        if identity:
            values["git_author_name"] = identity["name"]
            values["git_author_email"] = identity["email"]
    context_sha = hashlib.sha256(assembled["prompt"].encode()).hexdigest()
    if handoff and not resume:
        values["prompt"] += (
            _handoff_prompt(handoff)
            if handoff.get("kind") == "model-handoff"
            else "\n\nHistory: an earlier run of this card was interrupted; it is not a current executor. "
            "Preserve its work, inspect the current checkout and do not repeat completed steps:\n"
            + json.dumps(handoff, ensure_ascii=False)
        )
    if not resume and continuation and continuation != DEFAULT_CONTINUATION:
        values["prompt"] += "\n\n## Continuation\n\n" + continuation
    if resume and (
        previous.get("rules_digest") != assembled["rules_digest"]
        or previous.get("task_context_sha256") != context_sha
    ):
        values["prompt"] = (
            continuation_text + "\n\nUpdated task/rules context:\n" + assembled["prompt"]
        )
    # Per-job facts go after the task separator, so the shared stable prefix
    # stays byte-identical across cards and jobs, and task_context_sha256
    # (compared on resume) does not change with the job id.
    values["prompt"] = job_ownership_prompt(values["prompt"], task_id=task_id, job_id=job_id)
    from .channel_capacity import channel_of

    actual_prompt_sha = hashlib.sha256(values["prompt"].encode()).hexdigest()
    argv = _argv(profile, values, resume)
    if profile.get("execution_host"):
        from .execution_host import command as execution_host_command, remote_pid_path
        checkout = task.get("worktree") or str(root)
        argv = execution_host_command(
            profile["execution_host"], argv, cwd=checkout,
            pid_file=remote_pid_path(profile["execution_host"], checkout, job_id),
        )
    resolved_channel = channel_of(profile, fallback_model=model)
    from .project_context import _load as _load_project_context, _path as _project_context_path

    memory_scope = _load_project_context(_project_context_path(data, project_id)).get("worker_memory_scope")
    if not isinstance(memory_scope, dict) or not memory_scope.get("enabled"):
        memory_scope = None
    scope_runtime = _worker_scope_runtime(memory_scope, job_id)
    plan = dict(
        status="dispatched",
        job_status="dispatched",
        dispatched_at=datetime.now(UTC).isoformat(),
        task_id=task_id,
        batch=effective_batch,
        model=model,
        channel=resolved_channel,
        assignee=actor,
        effort=effort,
        **budgets,
        command=argv,
        prompt_sha256=actual_prompt_sha,
        task_context_sha256=context_sha,
        scope_sha256=assembled["scope_sha256"],
        rate_limit_retries=int(
            RATE_LIMIT_RETRIES if rate_limit_retries is None else rate_limit_retries
        ),
        rate_limit_backoff_seconds=(
            RATE_LIMIT_BACKOFF_SECONDS
            if rate_limit_backoff_seconds is None
            else rate_limit_backoff_seconds
        ),
        auto_resume_attempts=int(
            AUTO_RESUME_ATTEMPTS if auto_resume_attempts is None else auto_resume_attempts
        ),
        auto_resume_backoff_seconds=(
            AUTO_RESUME_BACKOFF_SECONDS
            if auto_resume_backoff_seconds is None
            else auto_resume_backoff_seconds
        ),
        body_sha256=hashlib.sha256(body.encode()).hexdigest(),
        body_revision=ledger["task_details"][task_id].get("body_revision") or 1,
        expected_updated_at=task["updated_at"],
        effective_next_action=task.get("next_action"),
        next_action_updated_at=task["updated_at"],
        next_action_age_seconds=_age_seconds(task["updated_at"]),
        task_mode=task.get("mode"),
        cross_family_on_policy_review=bool(cross_family_on_policy_review),
        command_receipt=[
            v.replace(values["prompt"], "<prompt:" + actual_prompt_sha + ">")
            for v in argv
        ],
        rules_digest=assembled["rules_digest"],
        rules_audience=assembled["rules_audience"],
        # The rule ids the packet delivers. A resumed job holds those of its
        # session: the same ones while the digest stands, or these when it moved.
        rules_delivered=assembled["rules_included"],
        controller=controller,
        job_id=job_id,
        worktree=task.get("worktree") or str(root),
        job_dir=str(jobdir),
        thread_file=values["thread_file"],
        report_file=values["report_file"],
        resume=resume,
        retry=retry,
        fallback_models=list(fallback_models),
        control_root=str(root),
        execution_origin=profile["execution_origin"],
        execution_host=profile.get("execution_host"),
        execution_host_pid_file=(
            remote_pid_path(profile["execution_host"], task.get("worktree") or str(root), job_id)
            if profile.get("execution_host") else None
        ),
        round_start=round_start,
        launch_runtime_env=runtime_check["launch_runtime_env"],
        runtime_requirements={
            key: value for key, value in runtime_check.items() if key != "launch_runtime_env"
        },
        worker_memory_scope=scope_runtime,
    )
    if resume:
        plan["round_check"] = round_check
    carried = handoff.get("continuation") if handoff else continuation
    if carried and carried != DEFAULT_CONTINUATION:
        plan["continuation"] = carried  # a fallback model gets it too
    if verify_commands:
        plan["verify"] = verify_commands
    if verify_failures and verify_failures.get("records"):
        plan["verify_failures"] = verify_failures
    from .persistent_storage import describe

    plan["storage"] = describe(jobdir)
    if failed_update:
        plan["failed_update"] = failed_update
    from .controller_wake import routing_warning

    warning = routing_warning(data, project_id)
    if warning and warning["configured"]:
        plan["wake_relay"] = warning
    if worktree_setup:
        plan["worktree_setup"] = worktree_setup
    if model_preference:
        plan["model_preference_warning"] = model_preference
    if dry_run:
        # A preview starts nothing and leaves the card as it is.
        return {
            **plan,
            "executed": False,
            "preview": True,
            "status": "preview",
            "job_status": "preview",
            "card_status": task["status"],
        }
    if not Path(plan["worktree"]).is_dir():
        raise ValueError(f"worktree directory does not exist: {plan['worktree']}")
    from .dispatch_health import require_available

    require_available(
        data,
        project_id,
        profile["execution_origin"],
        model,
        account=profile.get("account"),
    )
    from .account_pool import account_id, require_available as require_account_available

    require_account_available(data, account_id(model, profile))
    from .supervisor import daemon_once

    reconciled = daemon_once(data, project_id=project_id, ledger=ledger)
    try:
        if reconciled.get("reconciled"):
            # Replay just wrote finish facts for those attempts; the loaded copy
            # predates them, and the reaper judges by binding status and stamps.
            ledger = _load_ledger(data, project_id)
        # Ghost jobs must not hold the card or cross-project host/channel capacity.
        reap_lost_jobs(data, project_id, ledger=ledger)
        _reap_reserved_projects(data, skip_project_id=project_id)
    except (OSError, ValueError):
        pass
    binding = (
        _load_ledger(data, project_id).get("execution_bindings", {}).get(task_id, {})
    )
    if binding.get("status") == "running":
        raise ValueError(
            "this task already has a running worker; inspect it or use a separate isolated task/worktree"
        )
    if task["status"] in {"completed", "merged", "rejected", "superseded"}:
        raise ValueError(
            "closed card requires an explicit successor or metadata update before dispatch"
        )
    from .controller_lease import reserve

    reserve(
        data,
        project_id,
        task_id=task_id,
        job_id=job_id,
        owner=controller,
        token=controller_token,
        profile=profile,
        replace_job_id=_replace_job_id,
    )
    try:
        from .dispatch_health import claim_probe

        # Last, so a dispatch refused for capacity does not use up the probe.
        claim_probe(data, project_id, profile["execution_origin"], model)
        if resume:
            _write(jobdir / "thread", thread)
        _write(jobdir / "prompt.txt", values["prompt"])
        _atomic_write(
            jobdir / "job.json",
            {
                **plan,
                "data_root": str(data),
                "project_id": project_id,
                "profile": profile,
                "values": values,
            },
        )
        with _locked(index):
            current = json.loads(index.read_text()) if index.exists() else {}
            current[task_id] = plan
            _atomic_write(index, current)
        try:
            _record_job_history(
                {**plan, "data_root": str(data), "project_id": project_id},
                "dispatched", plan,
            )
        except (OSError, ValueError, KeyError) as exc:
            plan["metadata_warning_job_history"] = (
                "Job is dispatched, but bounded history could not be updated: "
                + str(exc)[:300]
            )
        if background:
            with (jobdir / "supervisor.log").open("ab") as log:
                launch_argv = _runner_argv(jobdir / "job.json")
                if scope_runtime["configured"] and scope_runtime["fallback"] is None:
                    launch_argv = _scoped_runner_argv(
                        jobdir / "job.json", scope_runtime["unit"], scope_runtime["limits"]
                    )
                process = subprocess.Popen(
                    launch_argv,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=os.name != "nt",
                    cwd=str(jobdir),
                    env=_runner_env(),
                )
            early = _runner_start_failure(process, jobdir)
            if early is not None:
                _record_runner_start_failure(
                    data, project_id, task_id, plan, jobdir, early
                )
                raise CollaborationRegistryError(
                    "the job supervisor exited at start; no worker ran: " + early,
                    failed_gate="runner_start",
                    job_id=plan.get("job_id"),
                )
            return {
                k: v
                for k, v in {
                    **plan,
                    "executed": True,
                    "supervisor_pid": process.pid,
                }.items()
                if k != "command"
            }
    except Exception:
        from .controller_lease import finish_reservation

        finish_reservation(data, project_id, task_id, job_id)
        raise
    if scope_runtime["configured"] and scope_runtime["fallback"] is None:
        result_code = _run_scoped_job(
            jobdir / "job.json", scope_runtime["unit"], scope_runtime["limits"]
        )
        result_path = jobdir / "result.json"
        result = json.loads(result_path.read_text(encoding="utf-8")) if result_path.exists() else {
            "job_id": job_id,
            "task_id": task_id,
            "status": "failed" if result_code else "completed",
            "failure_class": "runner-exit" if result_code else None,
            "return_code": result_code,
        }
    else:
        result = run_job(jobdir / "job.json")
    if "wake_relay" in plan:
        result["wake_relay"] = plan["wake_relay"]
    if worktree_setup and isinstance(result, dict):
        result = {**result, "worktree_setup": worktree_setup}
    return result


def _reserved_token(job):
    """Only the authorized reservation may use the current fence for a retry."""
    from .project_context import _load, _path

    doc = _load(_path(job["data_root"], job["project_id"]))
    lease = doc.get("controller_lease")
    if not lease:
        return None
    row = doc.get("dispatch_reservations", {}).get(job["task_id"], {})
    if (row.get("job_id"), row.get("owner"), row.get("fence")) != (
        job["job_id"], job.get("controller"), lease["fence"]
    ):
        raise ValueError("controller reservation no longer matches the job and active lease")
    return lease["token"]


def run_job(file):
    from .controller_lease import require, finish_reservation
    from .execution_lifecycle import ExecutionBindingError

    job = json.loads(Path(file).read_text(encoding="utf-8"))
    try:
        require(
            job["data_root"],
            job["project_id"],
            job.get("controller"),
            _reserved_token(job),
        )
        from .json_stream import trim_process_memory

        trim_process_memory()
        return _run_job(file)
    except ExecutionBindingError as exc:
        result = {
            "job_id": job["job_id"],
            "task_id": job["task_id"],
            "executed": False,
            "status": "failed",
            "reason": str(exc),
            "failure_class": "dispatch-validation",
            "card_projection": "preserved",
        }
        _atomic_write(Path(job["job_dir"]) / "result.json", result)
        _persist_job_terminal(job, result)
        from .execution_outbox import change

        change(
            Path(job["data_root"]),
            job["project_id"],
            "dispatch.validation-failed",
            job["task_id"],
            **{k: v for k, v in result.items() if k != "task_id"},
        )
        return result
    finally:
        try:
            finish_reservation(
                job["data_root"], job["project_id"], job["task_id"], job["job_id"]
            )
        except OSError:
            pass


RUNNER_START_CHECK_SECONDS = 2.0


def _runner_argv(job_file):
    """The supervisor command: this interpreter, this package, never the caller's cwd.

    ``-P`` keeps the launching directory off sys.path, so a checkout of an
    older Continuity in the caller's cwd cannot shadow the code that planned
    the job; _runner_env puts this package's own location first instead.
    """
    return [sys.executable, "-P", "-m", __name__, "--run-job", str(job_file)]


def _scoped_runner_argv(job_file, unit, limits):
    return [
        sys.executable, "-P", "-m", __name__, "--run-scoped-job",
        str(job_file), unit, json.dumps(limits, sort_keys=True),
    ]


def _worker_scope_runtime(memory_scope, job_id, systemd_run=None):
    enabled = isinstance(memory_scope, dict) and bool(memory_scope.get("enabled"))
    if not enabled:
        return {"configured": False, "limits": {}, "unit": None, "launcher": "direct", "fallback": None}
    available = shutil.which("systemd-run") if systemd_run is None else systemd_run
    if available and not _systemd_user_available():
        available = None
    scope_unit = (
        "continuity-worker-"
        + re.sub(r"[^A-Za-z0-9_.-]", "-", job_id)
        + "-"
        + uuid.uuid4().hex[:12]
        + ".scope"
    )
    return {
        "configured": True,
        "limits": memory_scope.get("limits", {}),
        "unit": scope_unit if available else None,
        "launcher": "systemd-run --user --scope" if available else "direct",
        "fallback": None if available else "systemd-run is unavailable; launched without a memory cgroup",
    }


def _systemd_user_available():
    if not shutil.which("systemctl"):
        return False
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show-environment"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def _scope_oom_kills(unit):
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", unit, "--property=ControlGroup", "--value"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    group = result.stdout.strip()
    if result.returncode or not group.startswith("/") or ".." in Path(group).parts:
        return False
    try:
        rows = (Path("/sys/fs/cgroup") / group.lstrip("/") / "memory.events").read_text()
    except OSError:
        return False
    return any(
        line.split()[0] == "oom_kill" and int(line.split()[1]) > 0
        for line in rows.splitlines()
        if len(line.split()) == 2 and line.split()[1].isdigit()
    )


def _scope_state(unit):
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show", unit, "--property=LoadState", "--property=Result", "--property=ControlGroup"],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def _fallback_from_scope(job_file, reason):
    job = json.loads(Path(job_file).read_text(encoding="utf-8"))
    scope = dict(job.get("worker_memory_scope") or {})
    scope.update(launcher="direct", unit=None, fallback=reason)
    _persist_job_fields(job, {"worker_memory_scope": scope})
    result = run_job(job_file)
    return 0 if result.get("status") == "completed" else 2


def _run_scoped_job(job_file, unit, limits):
    job_file = str(Path(job_file).resolve())
    command = ["systemd-run", "--user", "--scope", "--unit", unit]
    for key, value in sorted(limits.items()):
        command.extend(("--property", f"{key}={value}"))
    command.extend(("--", *_runner_argv(job_file)))
    try:
        process = subprocess.Popen(command, cwd=str(Path(job_file).parent), env=_runner_env())
    except OSError as exc:
        return _fallback_from_scope(
            job_file, f"systemd-run could not be started ({exc}); launched without a memory cgroup"
        )
    oom_killed = False
    while process.poll() is None:
        oom_killed = _scope_oom_kills(unit) or oom_killed
        time.sleep(0.05)
    return_code = process.wait()
    oom_killed = _scope_oom_kills(unit) or oom_killed
    state = _scope_state(unit)
    if return_code == 0 and not oom_killed:
        return 0
    if not oom_killed and (
        state is None
        or state.get("LoadState") == "not-found"
        or state.get("Result") not in {"success", "exit-code", "oom-kill"}
    ):
        return _fallback_from_scope(
            job_file, "systemd-run could not start a user scope; launched without a memory cgroup"
        )
    if not oom_killed and state.get("Result") != "oom-kill":
        return return_code
    try:
        subprocess.run(
            ["systemctl", "--user", "reset-failed", unit],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    job = json.loads(Path(job_file).read_text(encoding="utf-8"))
    failure = {
        "job_id": job["job_id"], "task_id": job["task_id"], "status": "failed",
        "reason": f"worker process was killed by the memory limit in systemd scope {unit}",
        "failure_class": "cgroup-oom", "return_code": return_code,
        "finished_at": datetime.now(UTC).isoformat(),
    }
    from .execution_lifecycle import finish_execution
    from .controller_lease import finish_reservation

    try:
        finish_execution(
            job["data_root"], project_id=job["project_id"], task_id=job["task_id"],
            assignee=job.get("assignee"), attempt_id=job.get("attempt_id") or job["job_id"],
            status="failed", return_code=return_code, reason=failure["reason"],
            failure_class="cgroup-oom", finished_at=failure["finished_at"],
        )
    except (OSError, ValueError, KeyError):
        pass
    try:
        finish_reservation(job["data_root"], job["project_id"], job["task_id"], job["job_id"])
    except (OSError, ValueError, KeyError):
        pass
    _persist_job_terminal(job, failure)
    _atomic_write(Path(job["job_dir"]) / "result.json", failure)
    from .execution_outbox import change

    change(
        Path(job["data_root"]), job["project_id"], "job.failed", job["task_id"],
        job_id=job["job_id"], status="failed", reason=failure["reason"],
        failure_class=failure["failure_class"],
    )
    return 2


def _runner_env():
    root = str(Path(__file__).resolve().parent.parent)
    rest = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p and p != root]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([root, *rest])}
    env.pop("CONTINUITY_CONTROLLER_TOKEN", None)
    env.pop("CONTINUITY_CONTROLLER_TOKEN_FILE", None)
    return env


def _worker_started(jobdir):
    """Whether the job directory shows that the supervisor got as far as a worker.

    The supervisor also exits nonzero when its job fails or is interrupted, so
    the exit code alone does not tell a dead supervisor from a quick worker.
    """
    if (_read_json(jobdir / "job.json") or {}).get("worker_pid"):
        return True
    # The pid record is best-effort; a saved outcome of a run says the same.
    result = _read_json(jobdir / "result.json") or {}
    return bool(result.get("executed")) and not str(result.get("reason")).startswith("spawn-error:")


def _runner_start_failure(process, jobdir, wait=RUNNER_START_CHECK_SECONDS):
    """The log tail when the supervisor ended at once without a worker, else None."""
    import time as _time

    deadline = _time.monotonic() + wait
    while _time.monotonic() < deadline:
        code = process.poll()
        # Only an integer exit status means the supervisor has ended.
        if isinstance(code, int) and not isinstance(code, bool):
            if code == 0 or _worker_started(jobdir):
                return None
            try:
                tail = (jobdir / "supervisor.log").read_text(encoding="utf-8", errors="replace")
            except OSError:
                tail = ""
            lines = [line for line in tail.strip().splitlines() if line.strip()]
            return f"exit {code}: " + (lines[-1][:400] if lines else "no output")
        _time.sleep(0.1)
    return None


def _record_runner_start_failure(data, project_id, task_id, plan, jobdir, reason):
    """End the attempt the supervisor never started, so the card is not left dispatched."""
    from .execution_lifecycle import record_job_outcome

    finished_at = datetime.now(UTC).isoformat()
    try:
        record_job_outcome(
            data,
            project_id,
            task_id,
            attempt_id=plan.get("attempt_id") or plan.get("job_id"),
            assignee=plan.get("assignee"),
            status="failed",
            reason="runner-start-failed",
            finished_at=finished_at,
        )
    except (OSError, ValueError, KeyError):
        pass
    try:
        job = json.loads((jobdir / "job.json").read_text(encoding="utf-8"))
        _persist_job_terminal(
            job,
            {"status": "failed", "return_code": None, "reason": "runner-start-failed",
             "message": reason, "finished_at": finished_at},
        )
    except (OSError, ValueError, KeyError):
        pass


def _verification_after_job(job, result, fetch):
    """Record check changes, then run dispatcher verification, for a finished job.

    Runs after the commits are fetched back so both read the authority
    repository. Never raises; each step reports its own status.
    """
    import importlib

    out = {}
    for name in ("check_changes", "dispatcher_verify"):
        if name == "dispatcher_verify" and result.get("failure_class") == "stopped":
            out[name] = {"status": "skipped", "reason": "the job was stopped by the controller"}
            continue
        try:
            module = importlib.import_module(f".{name}", __package__)
            out[name] = module.after_job(job, result, fetch)
        except Exception as exc:  # informational; the job result stands
            out[name] = {"status": "error", "reason": str(exc)[:300]}
    return out


def _job_identity(job):
    """The identity the job's commits must carry (resolved once, in the runner)."""
    values = job.get("values") or {}
    if values.get("git_author_name") and values.get("git_author_email"):
        return {"name": values["git_author_name"], "email": values["git_author_email"]}
    if "_commit_identity" not in job:
        from .commit_identity import expected

        try:
            job["_commit_identity"] = expected(job.get("data_root"), job["project_id"])
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            job["_commit_identity"] = None
    return job["_commit_identity"]


def _identity_environment(job):
    from .commit_identity import environment

    return environment(_job_identity(job))


def _normalize_commit_identity(job, result):
    """Re-create the job's commits that carry another identity (commit_identity.rewrite).

    Only base..head of this job on its own branch, and only when the start
    head is an ancestor of the end head; the card's commit follows the rewrite.
    """
    from . import commit_identity

    identity = _job_identity(job)
    base = (job.get("round_start") or {}).get("head")
    source = result.get("observed_cwd") or job.get("worktree")
    branch = result.get("observed_branch")
    head = result.get("observed_head")
    if not (identity and base and source and branch and head) or base == head:
        return None
    if not Path(source).is_dir():
        return None
    ancestor = subprocess.run(
        ["git", "-C", str(source), "merge-base", "--is-ancestor", base, head],
        capture_output=True, timeout=60, check=False,
    )
    if ancestor.returncode != 0:
        return {"status": "skipped", "reason": "the job's start is not an ancestor of its end"}
    try:
        keep = commit_identity.allowed(job.get("data_root"), job["project_id"])
        value = commit_identity.rewrite(source, branch, base, head, identity, keep=keep)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"status": "error", "reason": str(exc)[:300]}
    if value.get("status") == "rewritten":
        result["observed_head"] = value["new_head"]
        try:
            data = Path(job.get("data_root") or default_data_root())
            ledger = _load_ledger(data, job["project_id"])
            task = next((t for t in ledger["tasks"] if t["task_id"] == job["task_id"]), None)
            mapped = value["mapping"].get((task or {}).get("commit") or "")
            if mapped:
                from .collaboration_registry import update_task

                update_task(data, project_id=job["project_id"], task_id=job["task_id"], commit=mapped,
                            actor=job.get("assignee"))
        except (OSError, ValueError, KeyError, CollaborationRegistryError) as exc:
            value["card_warning"] = str(exc)[:300]
    return value


def _policy_test_commands(data_root, project_id):
    """The project's registered verify/check commands, as the job trace's test commands."""
    from . import verification_gate

    try:
        policy = verification_gate.load_policy(data_root, project_id)
    except Exception:  # an unreadable policy leaves the common runners
        return []
    return [
        row["command"]
        for row in (*(policy.get("verify") or []), *(policy.get("check") or []))
        if isinstance(row, dict) and isinstance(row.get("command"), str)
    ]


def _job_roots(job):
    """The directories a job's reads are named against: its worktree and the project's roots.

    Each is given as registered and as the filesystem resolves it, so that a
    path written either way is still named as the repository names it.
    """
    roots = [job.get("worktree")]
    registration = next(
        (
            item
            for item in list_projects(job.get("data_root"))
            if item["project_id"] == job.get("project_id")
        ),
        None,
    )
    if registration:
        roots.extend(registration.get("repository_roots") or [])
    named = []
    for root in roots:
        if not root:
            continue
        named.append(str(root))
        resolved = os.path.realpath(root)
        if resolved != str(root):
            named.append(resolved)
    return named


def _delivered_rules(job, prompt_file):
    """(rule ids, where they are known from) for a job's packet, or (None, None).

    A job dispatched since rules were recorded carries them (rules_delivered);
    an older one is read from its prompt file's rule markers. A resumed job
    whose continuation text carries none is unknown.
    """
    recorded = job.get("rules_delivered")
    if isinstance(recorded, list):
        return recorded, "assembly"
    try:
        prompt = Path(prompt_file).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None, None
    ids = job_trace.delivered_rules(prompt)
    return ids, ("prompt" if ids is not None else None)


def _append_job_report(job, section):
    """Add a section to the job's own report file when it stays within the report bound."""
    path = Path(job["report_file"]) if job.get("report_file") else None
    if path is None or not path.is_file():
        return
    text = path.read_text(encoding="utf-8")
    if "## Behaviour" in text:
        return
    content = text.rstrip("\n") + "\n\n" + section
    if len(content.encode()) <= 65536:
        _write(path, content)


def _behaviour_after_job(job, result, trace):
    """Behaviour diagnostics for a finished job: a report section and an event.

    Warnings only (job_trace.behaviour_report): they never change the job's
    result. The section goes to the job's own report file and a
    task.diagnostics-style event carries the same values; worker report
    lists both before the report text.

    The card's stored report is left as it is: the empty-round guard reads
    every number and file it names as evidence that the round produced
    something, and a diagnostic's counts and command text would count.
    """
    from . import diagnostics

    data = Path(job["data_root"])
    project_id, task_id, job_id = job["project_id"], job["task_id"], job["job_id"]
    try:
        report = job_trace.behaviour_report(
            trace, completed=result.get("status") == "completed"
        )
    except Exception as exc:  # informational; the job result stands
        return {"status": "error", "reason": str(exc)[:300]}
    stored = {
        "status": "recorded" if report["diagnostics"] else "clean",
        "counts": report["counts"],
    }
    if report["diagnostics"]:
        stored["diagnostics"] = report["diagnostics"]
    try:
        _persist_job_fields(job, {"behaviour": stored})
    except (OSError, ValueError, KeyError):
        pass
    if not report["diagnostics"]:
        return stored
    section = job_trace.behaviour_section(report)
    try:
        _append_job_report(job, section)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        task_record = next(
            (item for item in _load_ledger(data, project_id)["tasks"] if item["task_id"] == task_id),
            {},
        )
        diagnostics.record_event(
            data,
            project_id,
            task_id,
            report,
            assignee=job.get("assignee") or task_record.get("assignee"),
            model=job.get("model"),
            job_id=job_id,
            outcome="recorded",
        )
    except (OSError, ValueError, KeyError):
        pass
    return stored


def _fetch_back_job(job, result):
    """Fetch a finished job's observed branch and commits into the authority repo.

    Runs after the terminal job state is recorded, as a safety net for a worker
    that committed and finished without going through report_final. Never
    raises: the fetch result is informational and its failure is journaled by
    commit_fetch_back.fetch_back itself.
    """
    from . import commit_fetch_back

    data = Path(job.get("data_root") or default_data_root())
    project_id = job["project_id"]
    task_id = job["task_id"]
    task = None
    try:
        ledger = _load_ledger(data, project_id)
        task = next((t for t in ledger["tasks"] if t["task_id"] == task_id), None)
    except (OSError, ValueError, KeyError):
        task = None
    source = result.get("observed_cwd") or job.get("worktree")
    if not source or not Path(source).is_dir():
        return {"status": "skipped", "notes": ["no worker checkout to fetch from"]}
    branch = (
        result.get("observed_branch")
        or (task or {}).get("branch")
        or job.get("branch")
    )
    commit = (
        result.get("observed_head")
        or (task or {}).get("commit")
        or job.get("commit")
    )
    return commit_fetch_back.fetch_back(
        data,
        project_id,
        task_id,
        source=source,
        branch=branch,
        commit=commit,
        text=_job_report_text(job),
        job_id=job.get("job_id"),
        commit_is_head=bool(result.get("observed_head")),
    )


def _job_report_text(job):
    report_file = job.get("report_file")
    if not (report_file and Path(report_file).is_file()):
        return None
    try:
        from .delivery_records import read_report

        return read_report(report_file)["text"]
    except (OSError, ValueError, UnicodeError):
        return None


def _wake_undelivered(job, result):
    """Wake again for a commit found missing only after fetch-back.

    The supervisor already put what it could see into the job's end wake.
    """
    if result.get("undelivered"):
        return
    from .commit_fetch_back import job_delivery_gap, warning_line
    from .controller_wake import request_wake

    data = Path(job.get("data_root") or default_data_root())
    gap = job_delivery_gap(
        data,
        job["project_id"],
        job["task_id"],
        observed=result,
        baseline=result.get("delivery_baseline"),
        text=_job_report_text(job),
    )
    if not gap:
        return
    try:
        request_wake(
            data,
            job["project_id"],
            job["task_id"],
            job_id=job["job_id"],
            attempt_id=result.get("attempt_id"),
            assignee=job.get("assignee"),
            status=result.get("status"),
            model=job.get("model"),
            commit_warning=warning_line(gap),
            event_suffix="commit-not-delivered",
        )
    except (OSError, ValueError):
        pass  # advisory, like the end wake


def _run_job(file):
    from .supervisor import STOP_FILE, run_attempt

    job = json.loads(Path(file).read_text(encoding="utf-8"))
    job_state_warning = None
    from .runtime_origin import require_local

    def record_runtime(samples, check):
        # Samples are diagnostics: a worker that started must not fail because
        # they could not be stored.
        nonlocal job_state_warning
        try:
            _persist_job_runtime(job, samples, check)
        except (OSError, ValueError, KeyError) as exc:
            job_state_warning = "; ".join(
                part
                for part in (
                    job_state_warning,
                    "Worker is running, but its runtime samples could not be stored: "
                    + str(exc)[:300],
                )
                if part
            )

    if not job.get("execution_origin"):
        raise ValueError(
            "job has no host/profile binding; run it through its owning runtime"
        )
    require_local(
        job["execution_origin"],
        job["profile"].get("profile_provider", job["profile"]["provider"]),
    )
    require_policy_clear(
        job["data_root"], job["project_id"], job["task_id"], job["scope_sha256"]
    )
    try:
        _persist_job_running(job)
    except (OSError, ValueError, KeyError) as exc:
        job_state_warning = (
            "Worker is starting, but running job state could not be stored: "
            + str(exc)[:300]
        )
    # Read when the first command is classified: a job refused before it
    # starts must not run git for the policy.
    capture = Capture(
        job["job_dir"],
        lambda: _policy_test_commands(job["data_root"], job["project_id"]),
    )
    started_at = datetime.now(UTC).isoformat()
    values = {
        **job["values"],
        "thread_id": "{thread_id}",
        "prompt": "Continue the assigned task; preserve completed progress.",
    }
    resume_command = _argv(job["profile"], values, True) if job["retry"] else None
    background_policy, background_resume = _background_settings(job, values)
    retry = job["retry"]
    rate_limit_only = False
    runtime_requires = tuple(
        (job.get("runtime_requirements") or {}).get("requires") or ()
    )
    if not retry and job.get("rate_limit_retries"):
        try:
            resume_command = _argv(job["profile"], values, True)
        except ValueError:
            resume_command = None  # no resumable session for this adapter
        else:
            retry = int(job["rate_limit_retries"])
            rate_limit_only = True
    # Fallback models are the job's explicit answer to a transient failure;
    # without them the job waits and resumes the same session itself.
    auto_resume = 0 if job.get("fallback_models") else int(job.get("auto_resume_attempts") or 0)
    auto_resume_command = None
    if auto_resume:
        try:
            auto_resume_command = _argv(
                job["profile"], {**values, "prompt": AUTO_RESUME_PROMPT}, True
            )
        except ValueError:
            auto_resume = 0  # no resumable session for this adapter

    def record_process(info):
        nonlocal job_state_warning
        if job.get("execution_host"):
            try:
                from .execution_host import remote_pid

                info = {
                    **info,
                    "remote_pid": remote_pid(
                        job["execution_host"],
                        job.get("execution_host_pid_file")
                        or job["execution_session"]["pid_file"],
                    ),
                }
            except (OSError, ValueError, KeyError):
                pass
        try:
            _persist_job_fields(job, info)
            if worker_kill_guard.note(info.get("kill_guard")):
                # Listings read the history, which should say so while the job runs.
                _record_job_history({**job, "kill_guard": info["kill_guard"]}, "running")
        except (OSError, ValueError, KeyError) as exc:
            job_state_warning = "; ".join(
                part
                for part in (job_state_warning, "Worker process could not be recorded: " + str(exc)[:300])
                if part
            )

    def record_auto_resume(entries, waiting):
        nonlocal job_state_warning
        try:
            _persist_job_auto_resume(job, entries, waiting)
        except (OSError, ValueError, KeyError) as exc:
            job_state_warning = "; ".join(
                part
                for part in (
                    job_state_warning,
                    "Auto-resume state could not be stored: " + str(exc)[:300],
                )
                if part
            )

    def require_disk_headroom_for_auto_resume():
        from .disk_headroom import current as disk_headroom, observe as observe_disk_headroom

        work_root = Path(job["data_root"]) / "work"
        status = disk_headroom(
            work_root if work_root.exists() else Path(job["data_root"]),
            job["data_root"],
        )
        observe_disk_headroom(job["data_root"], job["project_id"], status)
        return status["message"] if status["state"] == "refuse" else None

    try:
        execution_session = None
        if job.get("execution_host"):
            from .execution_host import prepare

            execution_session = prepare(job["execution_host"], job["worktree"], job["job_id"])
            job["execution_session"] = execution_session
            _persist_job_fields(job, {"execution_session": execution_session})

        def stop_remote():
            if execution_session:
                from .execution_host import stop

                stop(job["execution_host"], execution_session["pid_file"])

        result = run_attempt(
            job["data_root"],
            project_id=job["project_id"],
            task_id=job["task_id"],
            assignee=job["assignee"],
            command=job["command"],
            model=job["model"],
            attempt_id=job["job_id"],
            report_file=job["report_file"],
            thread_file=job["thread_file"],
            resume_command=resume_command,
            retry=retry,
            retry_classes={"rate-limit"} if rate_limit_only else None,
            **(
                {
                    "retry_delay_seconds": job.get(
                        "rate_limit_backoff_seconds", RATE_LIMIT_BACKOFF_SECONDS
                    ),
                    "max_retry_wait_seconds": RATE_LIMIT_MAX_WAIT_SECONDS,
                }
                if rate_limit_only
                else {}
            ),
            timeout_seconds=job.get("timeout_seconds", LEGACY_TIMEOUT_SECONDS),
            idle_timeout_seconds=job.get(
                "idle_timeout_seconds", LEGACY_IDLE_TIMEOUT_SECONDS
            ),
            workdir=job["worktree"],
            on_output=capture,
            runtime_requires=runtime_requires,
            on_runtime_sample=record_runtime,
            rules_digest=job["rules_digest"],
            expected_scope=job.get("scope_sha256"),
            expected_updated_at=job.get("expected_updated_at"),
            rules_audience=job["rules_audience"],
            controller=job.get("controller"),
            command_receipt=job.get("command_receipt"),
            stop_file=str(Path(job["job_dir"]) / STOP_FILE),
            auto_resume=auto_resume,
            auto_resume_command=auto_resume_command,
            auto_resume_backoff_seconds=job.get(
                "auto_resume_backoff_seconds", AUTO_RESUME_BACKOFF_SECONDS
            ),
            on_auto_resume=record_auto_resume,
            before_auto_resume=require_disk_headroom_for_auto_resume,
            on_process_start=record_process,
            extra_env=lambda: _identity_environment(job),
            background_policy=background_policy,
            background_resume_command=background_resume,
            execution_host=bool(job.get("execution_host")),
            on_process_stop=stop_remote,
        )
    finally:
        capture.close()
    if execution_session:
        from .execution_host import fetch_back, quota_probe

        result["execution_host_sync"] = fetch_back(job["execution_host"], execution_session)
        if job.get("profile", {}).get("official_subscription"):
            result["execution_host_quota"] = quota_probe(
                job["execution_host"], job["profile"], cwd=execution_session["remote_worktree"]
            )
    usage = job_trace.summarize(
        capture.trace,
        attempt_id=result.get("attempt_id"),
        auto_resumes=result.get("auto_resume"),
        background_resumes=result.get("background_resumes"),
        started_at=started_at,
        finished_at=result.get("finished_at"),
        active_seconds=result.get("active_seconds"),
    )
    from . import opencodex_usage

    ended = {**job, "started_at": started_at, "finished_at": result.get("finished_at")}
    usage = opencodex_usage.attribute([(ended, usage)])[0]
    rules, rules_source = _delivered_rules(job, Path(job["job_dir"]) / "prompt.txt")
    reads = job_trace.reads_summary(
        capture.trace,
        rules=rules,
        rules_source=rules_source,
        roots=_job_roots(job),
    )
    behaviour = _behaviour_after_job(job, result, capture.trace)
    value = {
        **result,
        "job_id": job["job_id"],
        **({"model": job["model"]} if job.get("model") else {}),
        **({"channel": job["channel"]} if job.get("channel") else {}),
        "thread_file": job["thread_file"],
        "report_file": job["report_file"],
        "log_file": str(Path(job["job_dir"]) / "output.jsonl"),
        "log_truncated": capture.log_truncated,
        "worker_memory_scope": job.get("worker_memory_scope"),
        "executed": True,
        "usage": usage,
        "reads": reads,
        "behaviour": behaviour,
        **(
            {
                "runtime_requirements": job["runtime_requirements"],
                "launch_runtime_env": job["launch_runtime_env"],
            }
            if job.get("runtime_requirements")
            else {}
        ),
        **({"round_check": job["round_check"]} if job.get("round_check") else {}),
        **(
            {"metadata_warning_job_state": job_state_warning}
            if job_state_warning
            else {}
        ),
    }
    profile = job.get("profile", {})
    from .dispatch_health import record as record_health

    if profile.get("official_subscription") and capture.quota_events:
        try:
            from .subscription_quota import observed_windows, record as record_quota
            from .account_pool import account_id as resolve_account_id

            serialized_events = "\n".join(json.dumps(event, ensure_ascii=False) for event in capture.quota_events)
            for window in observed_windows(serialized_events):
                record_quota(
                    job["data_root"],
                    job["project_id"],
                    job["model"],
                    used_percent=window["used_percent"],
                    resets_at=window["resets_at"],
                    source="worker.rate-limit-event:" + job["job_id"],
                    official_subscription=True,
                    provider=job["execution_origin"]["provider"],
                    origin=job["execution_origin"],
                    window_type=window["window_type"],
                    account_id=resolve_account_id(job["model"], profile),
                )
        except (OSError, ValueError) as exc:
            value["quota_window_warning"] = str(exc)[:300]

    if (
        result.get("failure_class") == "quota-exhausted"
        and result.get("available_at")
        and profile.get("official_subscription")
    ):
        try:
            from .subscription_quota import record as record_quota
            from .account_pool import account_id as resolve_account_id

            value["quota_record"] = record_quota(
                job["data_root"],
                job["project_id"],
                job["model"],
                used_percent=100,
                resets_at=result["available_at"],
                source="worker.provider-error:" + job["job_id"],
                official_subscription=True,
                provider=job["execution_origin"]["provider"],
                origin=job["execution_origin"],
                window_type=result.get("window_type"),
                account_id=resolve_account_id(job["model"], profile),
            )
        except (OSError, ValueError) as exc:
            value["quota_record"] = {
                "status": "record-failed",
                "reason": str(exc)[:300],
            }
    elif result.get("failure_class") == "quota-exhausted":
        value["quota_record"] = {
            "status": "not-recorded",
            "reason": (
                "adapter is not declared as an official subscription"
                if not profile.get("official_subscription")
                else "provider error did not contain a usable reset time; dispatch remains paused by observed health"
            ),
        }
    recorded = value.get("quota_record")
    if (
        profile.get("provider") == "antigravity"
        and profile.get("official_subscription")
        and not job.get("execution_host")
        and not (isinstance(recorded, dict) and recorded.get("used_percent") == 100)
    ):
        # After every agy run, read the windows it just used (no model call), so
        # the next automatic choice and a reset-less quota error see real values.
        try:
            from .agy_probe import forget
            from .subscription_quota import refresh as refresh_quota

            forget()
            value["quota_record"] = refresh_quota(
                job["data_root"], job["project_id"], job["model"], provider="antigravity"
            )
        except (OSError, ValueError) as exc:
            value["quota_record"] = {"status": "refresh-failed", "reason": str(exc)[:300]}
    health_result = result
    refreshed = value.get("quota_record")
    if (
        result.get("failure_class") == "quota-exhausted"
        and not result.get("available_at")
        and isinstance(refreshed, dict)
        and type(refreshed.get("used_percent")) in (int, float)
        and refreshed["used_percent"] >= 100
        and refreshed.get("resets_at")
    ):
        health_result = {**result, "available_at": refreshed["resets_at"]}
    try:
        record_health(
            job["data_root"],
            job["project_id"],
            job["execution_origin"],
            job["model"],
            health_result,
            task_id=job["task_id"],
            attempt_id=job["job_id"],
            account=profile.get("account"),
        )
    except (OSError, ValueError) as exc:
        value["metadata_warning"] = (
            "Worker finished, but observed cooldown could not be stored: "
            + str(exc)[:300]
        )
    if result.get("status") == "completed":
        try:
            from .dispatch_health import record_success

            record_success(
                job["data_root"], job["project_id"],
                job["execution_origin"], job["model"],
            )
        except (OSError, ValueError):
            pass
    if result.get("failure_class") in {"policy-review", "output-incomplete"}:
        from .execution_outbox import change as record_stop

        record_stop(
            Path(job["data_root"]),
            job["project_id"],
            "dispatch.policy-stopped"
            if result["failure_class"] == "policy-review"
            else "dispatch.review-required",
            job["task_id"],
            job_id=job["job_id"],
            attempt_id=job["job_id"],
            scope_sha256=job["scope_sha256"],
            **(
                {
                    "provider_message": result["provider_message"],
                    "message": "policy-review: " + result["provider_message"][:300],
                }
                if result.get("provider_message")
                else {}
            ),
        )
    identity = _normalize_commit_identity(job, result)
    if identity:
        value["commit_identity"] = identity
        if identity.get("new_head"):
            value["observed_head"] = identity["new_head"]
    try:
        _atomic_write(Path(job["job_dir"]) / "result.json", value)
    except OSError:
        value["metadata_warning"] = (
            "Run finished, but the local result file could not be saved; inspect the execution outbox/events"
        )
    try:
        _persist_job_terminal(
            job, {**result, "usage": usage, "reads": reads, "behaviour": behaviour}
        )
    except (OSError, ValueError, KeyError) as exc:
        value["metadata_warning_job_state"] = str(exc)[:300]
    try:
        value["commits_fetch"] = _fetch_back_job(job, result)
    except Exception:
        value["commits_fetch"] = None
    _wake_undelivered(job, result)
    value.update(_verification_after_job(job, result, value.get("commits_fetch")))
    from .persistent_storage import end_job_temp

    end_job_temp(job["data_root"], job["job_id"])
    if (
        result.get("failure_class") == "policy-review"
        and job.get("cross_family_on_policy_review")
        and job.get("task_mode") == "review"
    ):
        try:
            value = _cross_family(job, result, value)
        except Exception as exc:
            value["cross_family"] = {"status": "deferred", "reason": str(exc)[:1024]}
    if (
        result.get("retryable")
        and result.get("failure_class") != "policy-review"
        and (
            job.get("retry", 0) == 0
            or result.get("retry_exhausted")
        )
        and job.get("fallback_models")
    ):
        try:
            value = _fallback(job, result, value)
        except Exception as exc:
            # A lease/capacity/I/O refusal to start the next attempt must not
            # erase the already finished attempt or silently replay it.
            value["fallback"] = {"status": "deferred", "reason": str(exc)[:1024]}
            from .execution_outbox import change

            try:
                change(
                    Path(job["data_root"]),
                    job["project_id"],
                    "dispatch.fallback-deferred",
                    job["task_id"],
                    attempt_id=job["job_id"],
                    reason=value["fallback"]["reason"],
                )
            except (OSError, ValueError, KeyError):
                value["metadata_warning"] = (
                    "Finished attempt retained; fallback notification could not be recorded"
                )
        try:
            _atomic_write(
                Path(job["job_dir"]) / "result.json",
                {
                    **(value.get("primary_result") or value),
                    "fallback_job_id": value.get("fallback_job_id"),
                },
            )
        except OSError:
            value["metadata_warning"] = (
                "Finished attempt retained in events; fallback result could not be saved locally"
            )
    try:
        from .worker_policy import launch_completion_hook

        receipt = launch_completion_hook(job, result)
        if receipt is not None:
            value["completion_hook"] = receipt
            _atomic_write(
                Path(job["job_dir"]) / "result.json",
                {
                    **(value.get("primary_result") or value),
                    "fallback_job_id": value.get("fallback_job_id"),
                    "completion_hook": receipt,
                },
            )
    except (OSError, ValueError, KeyError) as exc:
        value["metadata_warning_completion_hook"] = (
            "Worker result is retained, but the optional completion hook receipt could not be stored: "
            + str(exc)[:300]
        )
    return value


def _background_settings(job, values):
    """The project's background-work policy and the same-session resume argv."""
    from .background_work import CONTINUATION, normalize_policy
    from .worker_policy import background_policy

    try:
        policy = background_policy(job["data_root"], job["project_id"])
    except ValueError:
        policy = normalize_policy()  # an unreadable policy file keeps the default
    try:
        template = _argv(job["profile"], {**values, "prompt": CONTINUATION}, True)
    except ValueError:
        template = None  # this adapter cannot resume a session
    if template and not any("{thread_id}" in part for part in template):
        template = None
    return policy, template


def _persist_job_runtime(job, samples, check):
    """Store the worker's latest runtime sample and requirement check while it runs."""
    latest = samples[-1]
    job_path = Path(job["job_dir"]) / "job.json"
    current = json.loads(job_path.read_text(encoding="utf-8"))
    updated = {
        **current,
        "runtime_env": latest,
        "runtime_env_samples": samples,
        "runtime_env_check": check,
    }
    _atomic_write(job_path, updated)
    try:
        _record_job_history(
            {**current, "data_root": job["data_root"], "project_id": job["project_id"]},
            current.get("status") or "running",
            {"runtime_env": latest, "runtime_env_check": check},
        )
    except (OSError, ValueError, KeyError):
        pass
    index = Path(job["job_dir"]).parent.parent / "worker-jobs.json"
    _update_indexed_job(
        index,
        job["task_id"],
        job["job_id"],
        {"runtime_env": latest, "runtime_env_check": check},
    )
    return updated


def _persist_job_auto_resume(job, entries, waiting):
    """Mirror a running job's automatic resumes and current wait into job.json and the index."""
    _persist_job_fields(job, {"auto_resume": entries, "auto_resume_waiting": waiting})


def _persist_job_fields(job, fields):
    """Merge fields into job.json and, when it is still this job, the index row."""
    job_path = Path(job["job_dir"]) / "job.json"
    current = json.loads(job_path.read_text(encoding="utf-8"))
    _atomic_write(job_path, {**current, **fields})
    index = Path(job["job_dir"]).parent.parent / "worker-jobs.json"
    _update_indexed_job(index, job["task_id"], job["job_id"], fields)


def _persist_job_terminal(job, result):
    """Write the same terminal fact to the job document and its bounded index."""

    job_path = Path(job["job_dir"]) / "job.json"
    current = json.loads(job_path.read_text(encoding="utf-8"))
    terminal = {
        **current,
        "status": result.get("status"),
        "job_status": result.get("status"),
        "exit_code": result.get("return_code"),
        "reason": result.get("reason"),
        "failure_class": result.get("failure_class"),
        "error_excerpt": result.get("error_excerpt"),
        "auto_resume_waiting": None,
        "finished_at": result.get("finished_at") or datetime.now(UTC).isoformat(),
    }
    for key in (
        "auto_resume",
        "observed_cwd",
        "observed_head",
        "observed_branch",
        "runtime_tracking_error",
        "runtime_env",
        "runtime_env_samples",
        "runtime_env_check",
        "usage",
        "reads",
    ):
        if result.get(key) is not None:
            terminal[key] = result[key]
    _atomic_write(job_path, terminal)
    _record_job_history(job, result.get("status") or "unknown", result)
    index = Path(job["job_dir"]).parent.parent / "worker-jobs.json"
    with _locked(index):
        rows = json.loads(index.read_text(encoding="utf-8")) if index.exists() else {}
        indexed = rows.get(job["task_id"])
        if isinstance(indexed, dict) and indexed.get("job_id") == job["job_id"]:
            rows[job["task_id"]] = {
                **indexed,
                "status": terminal["status"],
                "job_status": terminal["job_status"],
                "exit_code": terminal["exit_code"],
                "reason": terminal["reason"],
                "failure_class": terminal["failure_class"],
                "error_excerpt": terminal["error_excerpt"],
                "auto_resume_waiting": None,
                **(
                    {"auto_resume": terminal["auto_resume"]}
                    if terminal.get("auto_resume")
                    else {}
                ),
                "finished_at": terminal["finished_at"],
                **(
                    {"runtime_env": terminal["runtime_env"]}
                    if terminal.get("runtime_env")
                    else {}
                ),
                **(
                    {"runtime_env_check": terminal["runtime_env_check"]}
                    if terminal.get("runtime_env_check")
                    else {}
                ),
                **({"usage": terminal["usage"]} if terminal.get("usage") else {}),
                **({"reads": terminal["reads"]} if terminal.get("reads") else {}),
            }
            _atomic_write(index, rows)
    return terminal


def _persist_job_running(job):
    from .dispatcher_verify import checkout_state

    job_path = Path(job["job_dir"]) / "job.json"
    current = json.loads(job_path.read_text(encoding="utf-8"))
    from .supervisor import _process_identity

    job["checkout_start"] = checkout_state(job["worktree"])
    running = {
        **current,
        "checkout_start": job["checkout_start"],
        "status": "running",
        "job_status": "running",
        "started_at": datetime.now(UTC).isoformat(),
        # Liveness evidence: the process that owns this job's lifecycle.
        "runner_pid": os.getpid(),
        "runner_identity": _process_identity(os.getpid()),
        "runner_host": socket.gethostname(),
    }
    _atomic_write(job_path, running)
    _record_job_history(job, "running", {"started_at": running["started_at"]})
    index = Path(job["job_dir"]).parent.parent / "worker-jobs.json"
    _update_indexed_job(
        index,
        job["task_id"],
        job["job_id"],
        {
            "runner_pid": running["runner_pid"],
            "runner_identity": running["runner_identity"],
            "runner_host": running["runner_host"],
            "status": "running",
            "job_status": "running",
            "started_at": running["started_at"],
        },
    )
    return running


def _git_text(checkout, *args, limit=4000):
    try:
        completed = subprocess.run(
            ["git", "-C", str(checkout), *args],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip()[:limit]


def job_ownership_prompt(text, *, task_id, job_id):
    """Put this job's sole ownership of the card at the top of the task part.

    A dispatched job is the only active job on its card. Workers have read
    creator, reviewer or earlier-run fields as another owner and reviewed the
    card instead of doing it, so the prompt says so before any card metadata.
    """
    from .collaboration_workflow import _TASK_MARK

    statement = (
        f"Card {task_id}, job {job_id}. You are the only worker on this card; no other "
        "executor is assigned. Do the card's work yourself. Continuity runs one active "
        "job per card and this job is it. Any creator, reviewer, dispatcher, earlier "
        "assignee or earlier model named below is history or routing, not a current owner."
    )
    mark = _TASK_MARK + "\n\n"
    head, separator, tail = text.partition(mark)
    if separator:
        return head + separator + statement + "\n\n" + tail
    return statement + "\n\n" + text


def _handoff_prompt(handoff):
    lines = [
        "",
        "",
        f"History (model handoff): an earlier run of this card by {handoff['from_model']} ended; "
        f"the card is now yours alone ({handoff['to_model']}). "
        "Preserve existing work, inspect the checkout below and do not repeat completed steps.",
        f"Worktree: {handoff['worktree']}",
        f"Branch: {handoff.get('branch') or 'unknown'}  HEAD: {handoff.get('head') or 'unknown'}",
    ]
    status = handoff.get("uncommitted_status")
    lines.append(
        "Uncommitted changes (git status --short):\n" + status
        if status
        else "Uncommitted changes: none reported"
    )
    if handoff.get("uncommitted_diffstat"):
        lines.append("Diffstat (git diff --stat HEAD):\n" + handoff["uncommitted_diffstat"])
    if handoff.get("next_action"):
        lines.append("Latest next_action on the card:\n" + handoff["next_action"])
    if handoff.get("last_report_excerpt"):
        lines.append(
            f"Earlier report from {handoff['from_model']} (history, excerpt):\n"
            + handoff["last_report_excerpt"]
        )
    if handoff.get("provider_message"):
        lines.append(
            f"Why the earlier {handoff['from_model']} run stopped (provider message):\n"
            + handoff["provider_message"]
        )
    lines.append("Continuation: " + handoff["continuation"])
    return "\n".join(lines)


def build_handoff(
    root,
    ledger,
    task,
    previous,
    to_model,
    *,
    continuation="Continue the assigned task; preserve completed progress.",
    reason="explicit-handoff",
    provider_message=None,
):
    """The continuation context for a card that moves to another model.

    The manual `worker handoff` and the automatic fallback both build it here,
    so no path hands the next model less than the checkout state, the latest
    next_action and the last report.
    """
    checkout = Path(previous.get("worktree") or task.get("worktree") or root)
    report_text = ""
    try:
        report_text = Path(previous["report_file"]).read_text(encoding="utf-8", errors="replace")
    except (OSError, KeyError):
        pass
    report_text = report_text or (
        ledger.get("task_details", {})
        .get(task["task_id"], {})
        .get("report", {})
        .get("text", "")
    )
    return {
        "kind": "model-handoff",
        "previous_job": previous.get("job_id"),
        "from_model": previous["model"],
        "to_model": to_model,
        "reason": reason,
        "worktree": str(checkout),
        "branch": _git_text(checkout, "rev-parse", "--abbrev-ref", "HEAD"),
        "head": _git_text(checkout, "rev-parse", "HEAD"),
        "uncommitted_status": _git_text(checkout, "status", "--short"),
        "uncommitted_diffstat": _git_text(checkout, "diff", "--stat", "HEAD"),
        "next_action": latest_instruction(
            task, ledger.get("execution_bindings", {}).get(task["task_id"], {})
        ),
        "last_report_excerpt": report_text.strip()[-2000:],
        **({"provider_message": provider_message} if provider_message else {}),
        "continuation": continuation.strip(),
    }


def stop_job(
    data_root,
    *,
    project_id,
    task_id,
    reason,
    controller=None,
    controller_token=None,
    wait_seconds=30,
):
    """Ask a card's running job to stop; the controller's audited decision.

    Writes ``stop-requested.json`` in the job directory. The job's supervisor
    sees it within a heartbeat, sends SIGTERM to the executor's process group
    (SIGKILL after a grace period) and ends the job as interrupted with
    failure_class ``stopped``: never retried, not counted as a worker round,
    commits still fetched back, dispatcher verification skipped. A handoff or
    resume can follow at once.
    """
    import time as _time

    from .controller_lease import require
    from .execution_lifecycle import job_id_of
    from .supervisor import STOP_FILE, process_state

    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("worker stop needs --reason; the stop is recorded on the job")
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= 600:
        raise ValueError("--wait-seconds must be 0-600")
    data = Path(data_root or default_data_root())
    require(data, project_id, controller, controller_token)
    ledger = _load_ledger(data, project_id)
    binding = ledger.get("execution_bindings", {}).get(task_id) or {}
    job_id = job_id_of(binding.get("attempt_id")) if binding.get("attempt_id") else None
    job = {}
    if job_id:
        try:
            job = json.loads(
                (project_data_dir(data, project_id) / "worker-jobs" / job_id / "job.json")
                .read_text(encoding="utf-8")
            )
        except (OSError, ValueError):
            job = {}
    runner = process_state(
        job.get("runner_pid"), job.get("runner_identity"), job.get("runner_host")
    )
    # Between attempts (a retry or automatic resume waiting for the provider)
    # the binding is not running, but the job and its supervisor are.
    waiting = (
        binding.get("status") != "running"
        and (job.get("job_status") or job.get("status")) == "running"
        and runner in {"alive", "remote"}
    )
    if not job_id or (binding.get("status") != "running" and not waiting):
        raise ValueError(
            f"card {task_id} has no running job"
            + (f" (last job {job_id} is {binding.get('status')})" if job_id else "")
        )
    job_dir = project_data_dir(data, project_id) / "worker-jobs" / job_id
    request = {
        "reason": reason.strip()[:2048],
        "requested_by": controller,
        "requested_at": datetime.now(UTC).isoformat(),
        "job_id": job_id,
    }
    _atomic_write(job_dir / STOP_FILE, request)
    from .execution_outbox import change

    change(data, project_id, "worker.stop-requested", task_id, **request)
    value = {
        "status": "stop-requested",
        "task_id": task_id,
        "job_id": job_id,
        "runner": runner,
        **request,
    }
    if runner == "gone":
        value["note"] = (
            "the job's supervisor is not running; `worker jobs` records it as lost "
            "after its heartbeat expires"
        )
        return value
    deadline = _time.monotonic() + wait_seconds
    while _time.monotonic() < deadline:
        current = (
            _load_ledger(data, project_id).get("execution_bindings", {}).get(task_id) or {}
        )
        ended = (
            job_id_of(current.get("attempt_id") or "") != job_id
            or current.get("status") != "running"
        )
        # The supervisor keeps running after the attempt ends (fetch-back,
        # verification, quota refresh); a handoff waits for it, so do we.
        runner_alive = process_state(
            job.get("runner_pid"), job.get("runner_identity"), job.get("runner_host")
        ) in {"alive", "remote"}
        if ended and not runner_alive:
            value["status"] = "stopped"
            value["job_status"] = current.get("status")
            value["next"] = [
                f"continuity worker handoff --project-id {project_id} --task-id {task_id} "
                "--to-model <model> --background --controller <controller> --controller-token-file PATH"
            ]
            return value
        _time.sleep(1)
    value["note"] = (
        "the executor was asked to stop; the supervisor is still finishing the job "
        "(fetch-back, verification, quota refresh). Run worker stop again with a longer "
        "--wait-seconds or wait before the handoff"
    )
    return value


def model_handoff(
    root,
    *,
    data_root=None,
    project_id=None,
    task_id,
    to_model,
    continuation="Continue the assigned task; preserve completed progress.",
    reason="explicit-handoff",
    dry_run=False,
    background=False,
    effort=None,
    controller=None,
    controller_token=None,
    actor=None,
    audience="worker",
    timeout_seconds=None,
    idle_timeout_seconds=None,
):
    """Start a new attempt on another model, carrying the checkout state with it."""

    registration = resolve_project(root, data_root)
    project_id = project_id or (registration or {}).get("project_id")
    if not project_id:
        raise ValueError("registered project root or project-id is required")
    data = Path(data_root or default_data_root())
    ledger = _load_ledger(data, project_id)
    task = next((t for t in ledger["tasks"] if t["task_id"] == task_id), None)
    if task is None:
        raise ValueError("task_id does not exist")
    previous = _indexed_job(data, project_id, task_id)
    if not previous:
        raise ValueError(
            "no recorded run exists for this task; start it with worker dispatch"
        )
    if previous.get("status") in {"dispatched", "running"}:
        raise ValueError(
            "the previous attempt is still running; wait for it to end or stop it before a handoff"
        )
    profiles_path = data / "executor-adapters.json"
    profiles = json.loads(profiles_path.read_text()) if profiles_path.exists() else {}
    if to_model not in profiles:
        raise ValueError(
            "model adapter is not configured; use continuity worker configure"
        )
    from_model = previous["model"]
    if to_model == from_model:
        raise ValueError(
            f"handoff target is the recorded model {from_model}; use worker resume to continue the same session"
        )
    from .executor_routing import _model_alias

    if not isinstance(continuation, str) or not continuation.strip():
        raise ValueError("continuation must not be empty")
    handoff = build_handoff(
        root, ledger, task, previous, to_model, continuation=continuation, reason=reason
    )
    if dry_run:
        return {"executed": False, "task_id": task_id, "handoff": handoff}
    next_assignee = "worker-" + _model_alias(to_model)
    result = dispatch(
        root,
        data_root=data,
        project_id=project_id,
        task_id=task_id,
        model=to_model,
        effort=effort,
        assignee=next_assignee,
        background=background,
        controller=controller,
        controller_token=controller_token,
        audience=audience,
        timeout_seconds=timeout_seconds,
        idle_timeout_seconds=idle_timeout_seconds,
        handoff=handoff,
        reassign=True,
        reassign_actor=actor or controller,
    )
    from .execution_outbox import change

    change(
        data,
        project_id,
        "dispatch.handoff",
        task_id,
        from_model=from_model,
        to_model=to_model,
        reason=reason,
        previous_job=previous.get("job_id"),
        job_id=result.get("job_id"),
        from_assignee=previous.get("assignee"),
        to_assignee=next_assignee,
    )
    return {
        **result,
        "handoff_from": from_model,
        "handoff_to": to_model,
        "previous_job": previous.get("job_id"),
    }


def _job_handoff(job, result, to_model):
    """Continuation context for an automatic move of a finished job to another model."""
    ledger = _load_ledger(Path(job["data_root"]), job["project_id"])
    task = next(t for t in ledger["tasks"] if t["task_id"] == job["task_id"])
    return build_handoff(
        job["control_root"],
        ledger,
        task,
        job,
        to_model,
        continuation=job.get("continuation") or DEFAULT_CONTINUATION,
        reason=result.get("failure_class") or "fallback",
        provider_message=result.get("provider_message"),
    )


def _fallback(job, result, value):
    from .execution_outbox import change
    from .runtime_routing import statistics
    from .executor_routing import _model_alias
    from .subscription_quota import automatic_available

    availability = statistics(job["data_root"], job["project_id"])
    from .channel_capacity import has_capacity
    from .collaboration_registry import _load_ledger
    from .dispatch_health import is_available as health_available
    from .model_constraints import allowed as model_allowed, load_profiles

    from .model_constraints import effective as effective_constraints

    constraints = effective_constraints(
        _load_ledger(Path(job["data_root"]), job["project_id"])
        .get("task_details", {})
        .get(job["task_id"], {})
    )
    profiles = load_profiles(job["data_root"])
    candidates = [
        m
        for m in job["fallback_models"]
        if not availability.get(_model_alias(m), {}).get("unavailable_until")
        and automatic_available(job["data_root"], job["project_id"], m)
        and health_available(
            job["data_root"],
            job["project_id"],
            (profiles.get(m) or {}).get("execution_origin"),
            m,
            account=(profiles.get(m) or {}).get("account"),
        )
        and model_allowed(constraints, profiles, m)
    ]
    with_capacity = [
        m
        for m in candidates
        if has_capacity(
            job["data_root"],
            job["project_id"],
            profiles.get(m),
            exclude=(job["project_id"], job["task_id"]),
        )
    ]
    if with_capacity:
        candidates = with_capacity
    if not candidates:
        return value
    next_model, *remaining = candidates
    next_assignee = "worker-" + _model_alias(next_model)
    # Keep the old reservation until reserve() swaps it atomically under the
    # context lock, after validating the current lease and replacement capacity.
    next_result = dispatch(
        job["control_root"],
        data_root=job["data_root"],
        project_id=job["project_id"],
        task_id=job["task_id"],
        model=next_model,
        effort=job["effort"],
        timeout_seconds=job.get("timeout_seconds", LEGACY_TIMEOUT_SECONDS),
        idle_timeout_seconds=job.get(
            "idle_timeout_seconds", LEGACY_IDLE_TIMEOUT_SECONDS
        ),
        assignee=next_assignee,
        retry=job["retry"],
        controller=job.get("controller"),
        controller_token=_reserved_token(job),
        audience=job["rules_audience"],
        fallback_models=remaining,
        _replace_job_id=job["job_id"],
        handoff=_job_handoff(job, result, next_model),
        reassign=True,
        reassign_actor=job.get("controller"),
    )
    try:
        change(
            Path(job["data_root"]),
            job["project_id"],
            "dispatch.fallback",
            job["task_id"],
            from_model=job["model"],
            to_model=next_model,
            reason=result.get("failure_class"),
            message=f"fallback from {job['model']} ({result.get('failure_class')}) -> {next_model}",
            previous_job=job["job_id"],
            from_assignee=job["assignee"],
            to_assignee=next_assignee,
        )
    except (OSError, ValueError, KeyError):
        next_result["metadata_warning"] = (
            "Fallback result retained; fallback notification could not be recorded"
        )
    return {
        **next_result,
        "previous_jobs": [job["job_id"], *next_result.get("previous_jobs", [])],
        "primary_job_id": job["job_id"],
        "fallback_job_id": next_result["job_id"],
        "primary_result": value,
    }


def _cross_family(job, result, value):
    """Move a policy-reviewed review card to a model of another family (opt-in)."""
    from .dispatch_health import is_available as health_available
    from .execution_outbox import change
    from .executor_routing import _model_alias
    from .model_constraints import allowed as model_allowed, load_profiles
    from .runtime_origin import require_local
    from .subscription_quota import automatic_available

    data = Path(job["data_root"])
    profiles = load_profiles(job["data_root"])
    from .model_constraints import effective as effective_constraints

    constraints = effective_constraints(
        _load_ledger(data, job["project_id"])
        .get("task_details", {})
        .get(job["task_id"], {})
    )

    def family(name):
        return _model_alias(profiles.get(name, {}).get("provider_model") or name)

    def local(name):
        try:
            origin = profiles[name].get("execution_origin")
            require_local(origin, profiles[name].get("profile_provider", profiles[name]["provider"]))
        except (KeyError, TypeError, ValueError):
            return False
        return True

    current = family(job["model"])
    ordered = [*job.get("fallback_models", []), *sorted(profiles)]
    candidates = [
        m
        for m in dict.fromkeys(ordered)
        if m in profiles
        and family(m) != current
        and local(m)
        and automatic_available(job["data_root"], job["project_id"], m)
        and health_available(
            job["data_root"],
            job["project_id"],
            profiles[m].get("execution_origin"),
            m,
            account=profiles[m].get("account"),
        )
        and model_allowed(constraints, profiles, m)
    ]
    if not candidates:
        return {
            **value,
            "cross_family": {
                "status": "no-candidate",
                "reason": f"no configured, available adapter outside the {current} family",
            },
        }
    next_model = candidates[0]
    next_assignee = "worker-" + _model_alias(next_model)
    message = result.get("provider_message") or ""
    clear_policy_review(
        job["control_root"],
        data_root=job["data_root"],
        project_id=job["project_id"],
        task_id=job["task_id"],
        job_id=job["job_id"],
        reason=(
            f"automatic cross-family reassignment of a review card from {job['model']} to "
            f"{next_model}; provider message: {message[:1500] or 'none'}"
        ),
        actor=job.get("controller") or "operator",
        controller=job.get("controller"),
        controller_token=_reserved_token(job),
    )
    next_result = dispatch(
        job["control_root"],
        data_root=job["data_root"],
        project_id=job["project_id"],
        task_id=job["task_id"],
        model=next_model,
        effort=job["effort"],
        timeout_seconds=job.get("timeout_seconds", LEGACY_TIMEOUT_SECONDS),
        idle_timeout_seconds=job.get("idle_timeout_seconds", LEGACY_IDLE_TIMEOUT_SECONDS),
        assignee=next_assignee,
        retry=job["retry"],
        controller=job.get("controller"),
        controller_token=_reserved_token(job),
        audience=job["rules_audience"],
        _replace_job_id=job["job_id"],
        handoff=_job_handoff(job, result, next_model),
        reassign=True,
        reassign_actor=job.get("controller"),
    )
    try:
        change(
            data,
            job["project_id"],
            "dispatch.cross-family",
            job["task_id"],
            from_model=job["model"],
            to_model=next_model,
            reason="policy-review",
            message=f"policy-review on {job['model']} -> reassigned to {next_model}: {message[:300]}",
            provider_message=message,
            previous_job=job["job_id"],
            from_assignee=job["assignee"],
            to_assignee=next_assignee,
        )
    except (OSError, ValueError, KeyError):
        next_result["metadata_warning"] = (
            "Cross-family result retained; the reassignment notice could not be recorded"
        )
    return {
        **next_result,
        "previous_jobs": [job["job_id"], *next_result.get("previous_jobs", [])],
        "primary_job_id": job["job_id"],
        "fallback_job_id": next_result["job_id"],
        "primary_result": value,
    }


# Jobs whose report can still change, or that ended without finishing the work.
INTERIM_JOB_STATUSES = frozenset({"dispatched", "running", "interrupted", "lost"})


def report_job_state(data_root, project_id, task_id):
    """`(job_id, job_status)` of the card's latest job; status is None without a job."""
    job = _indexed_job(data_root, project_id, task_id)
    if not isinstance(job, dict):
        return None, None
    job_status = job.get("job_status") or job.get("status")
    if job_status == "running" and any(
        row["job_id"] == job.get("job_id")
        for row in find_lost_jobs(data_root, project_id)
    ):
        job_status = "lost"
    return job.get("job_id"), job_status


def _indexed_job(data_root, project_id, task_id):
    """The card's latest job as the worker-jobs index holds it, or None."""
    data = Path(data_root or default_data_root())
    try:
        from .json_stream import object_member

        job = object_member(
            project_data_dir(data, project_id) / "worker-jobs.json", task_id
        )
    except (OSError, ValueError):
        return None
    if isinstance(job, dict):
        return job
    return _history_job_for_task(data, project_id, task_id)


def _runtime_report_lines(data_root, project_id, task_id):
    """`worker report` lines for the job's runtime: the environment and the card's requirements."""
    job = _indexed_job(data_root, project_id, task_id)
    if not job:
        return ""
    lines = []
    if isinstance(job.get("runtime_env"), dict):
        lines.append("runtime_env " + runtime_env.summary(job["runtime_env"]))
    declared = job.get("runtime_requirements") or {}
    if declared.get("requires"):
        check = job.get("runtime_env_check") or {}
        unmet = ", ".join(row["requirement"] for row in check.get("unmet") or [])
        lines.append(
            f"runtime_requirements requires={','.join(declared['requires'])} "
            f"preflight={declared.get('status')}/{declared.get('action')} "
            f"after_start={check.get('status') or 'unknown'}"
            + (f" unmet={unmet}" if unmet else "")
        )
    guard = job.get("kill_guard")
    if worker_kill_guard.note(guard):
        lines.append(f"{worker_kill_guard.note(guard)} {guard.get('warning') or ''}".strip())
    lines.extend(_job_error_lines(job, project_id, task_id))
    return "".join(line + "\n" for line in lines)


def _usage_report_lines(data_root, project_id, task_id):
    """The worker report lines for the job's usage and its behaviour diagnostics."""
    from . import diagnostics

    job = _indexed_job(data_root, project_id, task_id)
    if not isinstance(job, dict):
        return ""
    lines = []
    usage = job_trace.usage_line(job.get("usage"))
    if usage:
        lines.append(usage)
    from . import opencodex_usage

    lines.extend(opencodex_usage.lines(job.get("usage")))
    behaviour = job.get("behaviour")
    if isinstance(behaviour, dict) and behaviour.get("diagnostics"):
        # The same values the report's Behaviour section holds, so a reader
        # of the summary page need not page to the end of a long report.
        lines.append(f"behaviour: {len(behaviour['diagnostics'])} warning(s)")
        lines.extend(diagnostics.render_summary(behaviour["diagnostics"]).splitlines())
    return "".join(line + "\n" for line in lines)


def _job_error_lines(job, project_id, task_id):
    """What the provider said and what the job does about it, for `worker report`."""
    lines = []
    waiting = job.get("auto_resume_waiting")
    if isinstance(waiting, dict):
        lines.append(
            f"auto_resume waiting reason={waiting.get('reason')} "
            f"resume_at={waiting.get('resume_at')} attempt={waiting.get('attempt')}"
        )
    status = job.get("job_status") or job.get("status")
    if job.get("error_excerpt") and status in {"failed", "interrupted"}:
        lines.append(
            f"last_error failure_class={job.get('failure_class') or 'unknown'} "
            f"{job['error_excerpt']}"
        )
    if job.get("failure_class") == "provider-config":
        lines.append(
            "next: fix the adapter (wire API / provider model) with "
            f"`continuity worker configure --model {job.get('model') or '<model>'} ...`, "
            f"or `continuity worker handoff --project-id {project_id} --task-id {task_id} "
            "--to-model <model>`"
        )
    return lines


def _amendment_report_lines(data_root, project_id, task_id):
    """`worker report` lines listing controller amendments and delivery state."""
    from .worker_amendments import report_lines

    return report_lines(data_root, project_id, task_id)


def _board_report_lines(data_root, project_id, task_id):
    """`worker report` lines listing the job's board posts sent and received."""
    from .worker_board import report_lines

    try:
        return report_lines(data_root, project_id, task_id)
    except (OSError, ValueError):
        return ""


def _interim_notice(job_id, job_status):
    detail = {
        "running": "is still running",
        "dispatched": "has not started yet",
        "interrupted": "was interrupted before it finished",
        "lost": "was lost (its process is gone)",
    }[job_status]
    return (
        f"INTERIM report: job {job_id} {detail}; this is the worker's latest "
        "progress, not a final report.\n"
    )


def _stop_detail(args, project):
    """What the provider said about the card's latest job, for a missing report."""
    try:
        data = Path(args.data_root or default_data_root())
        project_id = args.project_id or (project or {})["project_id"]
        job = _indexed_job(data, project_id, args.task_id)
    except (OSError, ValueError, KeyError, TypeError):
        return ""
    if not isinstance(job, dict):
        return ""
    try:
        result = json.loads(
            (Path(job["job_dir"]) / "result.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError, KeyError, TypeError):
        result = None
    if not isinstance(result, dict):
        # Still running, possibly waiting to resume automatically.
        lines = _job_error_lines(job, project_id, args.task_id)
        return ("; " + "; ".join(lines)) if lines else ""
    message = result.get("provider_message") or result.get("error_excerpt")
    if not message:
        return ""
    label = result.get("failure_class") or result.get("status") or "stopped"
    detail = f"; job {job.get('job_id')} ended {label}. Provider message: {message}"
    if label == "provider-config":
        detail += (
            ". Fix the adapter (wire API / provider model) with `continuity worker configure`, "
            "or hand the card to another model with `continuity worker handoff`"
        )
    return detail


def _card_from_arguments(args):
    """`--title/--body` make dispatch a one-step "create the card and send it"."""
    title = getattr(args, "title", None)
    body = getattr(args, "body", None)
    body_file = getattr(args, "body_file", None)
    if not (title or body or body_file):
        return None
    if args.worker_action != "dispatch":
        raise ValueError("--title/--body create a card and apply to dispatch only")
    if body and body_file:
        raise ValueError("pass --body or --body-file, not both")
    if body_file:
        from .delivery_records import read_report

        body = read_report(body_file)["text"]
    if not title or not (body or "").strip():
        raise ValueError("creating a card needs both --title and --body (or --body-file)")
    project_id = args.project_id
    if not project_id:
        registration = resolve_project(args.root, args.data_root)
        project_id = (registration or {}).get("project_id")
        if not project_id:
            raise ValueError("registered project root or --project-id is required")
        args.project_id = project_id
    data = Path(args.data_root or default_data_root())
    ledger = _load_ledger(data, project_id)
    if any(t["task_id"] == args.task_id for t in ledger["tasks"]):
        raise ValueError(
            f"card {args.task_id} already exists; drop --title/--body to dispatch it, "
            "or change it with task update"
        )
    from .collaboration_registry import add_task

    return add_task(
        data,
        project_id=project_id,
        task_id=args.task_id,
        lane_id=getattr(args, "lane_id", None) or "main",
        mode="patch",
        priority="p1",
        title=title,
        objective=title,
        next_action="Read the card body and start",
        exit_criteria=["Report what changed, how it was checked, and what was not checked"],
        body=body,
        actor=getattr(args, "controller", None) or os.environ.get("CONTINUITY_ASSIGNEE") or None,
    )


def _request_closing_stop(path, args):
    from .dispatcher_verify import STOPPED

    if not 0 <= args.wait_seconds <= 600:
        raise ValueError("--wait-seconds must be 0-600")
    with _locked(path):
        job = json.loads(path.read_text())
        marker = job.get("verification") or {}
        if marker.get("status") not in {"running", "queued"}:
            raise ValueError("the job has no running closing step")
        marker["stop_requested"] = args.reason or True
        _atomic_write(path, job)
    deadline = time.monotonic() + args.wait_seconds
    while time.monotonic() < deadline:
        marker = json.loads(path.read_text())["verification"]
        if marker.get("reason") == STOPPED:
            return {"status": "stopped", "reason": STOPPED}
        time.sleep(0.1)
    return {"status": "pending", "reason": "the supervisor has not reacted to the stop request"}


def _closing_command(args):
    from . import controller_lease, dispatcher_verify

    data = Path(args.data_root or default_data_root())
    project = args.project_id or (resolve_project(args.root, data) or {}).get("project_id")
    task = args.task_id
    if not project or not controller_lease.require(data, project, args.controller, args.controller_token):
        raise ValueError("a project and controller lease are required")
    indexed = _indexed_job(data, project, task) or {}
    identity = indexed.get("job_id")
    if not identity or not re.fullmatch(r"job-[a-zA-Z0-9_-]+", identity):
        raise ValueError("the card has no job")
    folder = project_data_dir(data, project) / "worker-jobs" / identity
    job = json.loads((folder / "job.json").read_text())
    if (job.get("project_id"), job.get("task_id"), job.get("job_id")) != (project, task, identity):
        raise ValueError("job does not belong to this project and card")
    job.update(data_root=str(data), job_dir=str(folder))
    binding = _load_ledger(data, project).get("execution_bindings", {}).get(task, {})
    if ((job.get("job_status") or job.get("status")) not in {"completed", "failed", "interrupted", "lost"}
            or job.get("status") in {"running", "dispatched"} or binding.get("status") == "running"):
        raise ValueError("the job is not positively finished")
    if args.worker_action == "verify-stop":
        return _request_closing_stop(folder / "job.json", args)
    reservation = "verify-" + uuid.uuid4().hex[:16]
    controller_lease.reserve(data, project, task_id=task, job_id=reservation, owner=args.controller,
                             token=args.controller_token, profile=job["profile"])
    try:
        if (_indexed_job(data, project, task) or {}).get("job_id") != identity:
            raise ValueError("a newer job started")
        tip = (job.get("verification") or {}).get("commit") or job.get("observed_head")
        checkout = job.get("worktree")
        if not checkout or not Path(checkout).is_dir():
            raise ValueError("the job worktree is missing")
        if not tip or dispatcher_verify._commit(checkout, "HEAD") != tip:
            raise ValueError("worktree HEAD must match the job's recorded commit")
        if dispatcher_verify._dirty(checkout)[0] is not False:
            raise ValueError("the worktree must be clean")
        return dispatcher_verify.after_job({**job, "rerun": True}, {}, {"verified": [tip]})
    finally:
        controller_lease.finish_reservation(data, project, task, reservation)


def command(args):
    from .planning_api import render

    if args.worker_action == "jobs":
        value = list_jobs(
            args.data_root,
            project_id=args.project_id,
            root=args.root,
            status=args.status,
            since=args.since,
            max_results=args.max_results,
        )
    elif args.worker_action == "configure":
        value = configure(
            args.data_root,
            model=args.model,
            provider=args.provider,
            profile_provider=args.profile_provider,
            official_subscription=args.official_subscription,
            tier=args.tier,
            account=args.account,
            account_home=args.account_home,
            channel=args.channel,
            provider_model=args.provider_model,
            executable=args.executable,
            argv=json.loads(args.argv_json) if args.argv_json else None,
            resume_argv=json.loads(args.resume_argv_json)
            if args.resume_argv_json
            else None,
            execution_host=json.loads(args.execution_host_json) if args.execution_host_json else None,
        )
    elif args.worker_action == "report":
        from .delivery_records import detail_view
        from .report_writing import report_header_lines

        project = resolve_project(args.root, args.data_root)
        value = detail_view(
            args.data_root,
            args.project_id or (project or {})["project_id"],
            args.task_id,
            True,
        )
        if not value.get("report"):
            raise ValueError(
                "no final report is attached yet" + _stop_detail(args, project)
            )
        report = value["report"]
        text = report["text"]
        project_for_job = args.project_id or (project or {})["project_id"]
        job_id, job_status = report_job_state(args.data_root, project_for_job, args.task_id)
        final = job_status not in INTERIM_JOB_STATUSES
        if os.environ.get("CONTINUITY_ROLE") != "worker" and not os.environ.get("CONTINUITY_JOB_ID"):
            try:
                from .controller_wake import acknowledge_task_wakes

                acknowledge_task_wakes(
                    args.data_root,
                    project_for_job,
                    args.task_id,
                    job_id=job_id,
                    include_running=job_status in {"running", "dispatched"},
                    actor=os.environ.get("CONTINUITY_ASSIGNEE")
                    or os.environ.get("CONTINUITY_CONTROLLER")
                    or "controller",
                )
            except (OSError, ValueError):
                pass
        interim = "" if final else _interim_notice(job_id, job_status)
        runtime = _runtime_report_lines(args.data_root, project_for_job, args.task_id)
        usage = _usage_report_lines(args.data_root, project_for_job, args.task_id)
        amendments = _amendment_report_lines(
            args.data_root, project_for_job, args.task_id
        )
        board = _board_report_lines(args.data_root, project_for_job, args.task_id)
        # VI-6: the stamp (or "running" while the dispatcher's commands run).
        from .dispatcher_verify import report_line as verification_line

        verification = verification_line(args.data_root, project_for_job, args.task_id)
        writing = report_header_lines(
            value.get("writing_warnings") or report.get("writing_warnings") or []
        )
        digest = hashlib.sha256(text.encode()).hexdigest()
        if report.get("sha256") and report["sha256"] != digest:
            raise ValueError("report integrity mismatch")
        # No --offset and no --full: a bounded summary, so reading a report does
        # not flood the caller's context; --offset/--full page through the rest.
        summary_page = args.offset is None and not args.full
        offset = args.offset or 0
        if not 1024 <= args.max_output_bytes <= 131072 or not 0 <= offset <= len(text):
            raise ValueError("invalid report output budget/range")
        if args.full and len(text.encode()) + 1 > args.max_output_bytes:
            raise ValueError(
                "full report exceeds budget; increase max-output-bytes or read explicit pages"
            )
        if args.full:
            # --full is the report text itself; the stamp is on the summary page.
            print(interim + text)
            return 0
        state = f"final={str(final).lower()} job_status={job_status or 'none'}"
        if summary_page:
            segment = (
                text.encode()[: min(REPORT_SUMMARY_BYTES, args.max_output_bytes - 256)]
                .decode("utf-8", "ignore")
            )
            end = len(segment)
            from .check_changes import report_section as checks_changed_section

            checks = "".join(
                line + "\n"
                for line in checks_changed_section(
                    project_for_job, args.task_id, value.get("check_changes")
                )
            )
            print(
                f"report_sha256={digest} bytes={len(text.encode())} {state} "
                f"next_offset_chars={end if end < len(text) else 'none'} summary=true\n"
                + runtime
                + usage
                + checks
                + amendments
                + board
                + interim
                # The stamp follows the INTERIM notice and precedes the content;
                # paged reads (--offset) keep the body as the report itself.
                + verification
                + writing
                + report_headings(text)
                + segment
            )
            return 0
        segment = (
            text[offset:]
            .encode()[: args.max_output_bytes - 256]
            .decode("utf-8", "ignore")
        )
        end = offset + len(segment)
        print(
            f"report_sha256={digest} bytes={len(text.encode())} {state} "
            f"next_offset_chars={end if end < len(text) else 'none'}\n"
            + runtime
            + usage
            + amendments
            + board
            + interim
            + segment
        )
        return 0
    elif args.worker_action == "handoff":
        value = model_handoff(
            args.root,
            data_root=args.data_root,
            project_id=args.project_id,
            task_id=args.task_id,
            to_model=args.to_model,
            continuation=args.continuation,
            reason=args.reason,
            dry_run=args.dry_run,
            background=args.background,
            effort=args.effort,
            controller=args.controller,
            controller_token=args.controller_token,
            actor=args.actor,
            audience=args.audience,
            timeout_seconds=args.timeout_seconds,
            idle_timeout_seconds=args.idle_timeout_seconds,
        )
    elif args.worker_action in {"verify", "verify-stop"}:
        value = _closing_command(args)
    elif args.worker_action == "stop":
        value = stop_job(
            args.data_root,
            project_id=args.project_id,
            task_id=args.task_id,
            reason=args.reason,
            controller=args.controller,
            controller_token=args.controller_token,
            wait_seconds=args.wait_seconds,
        )
    elif args.worker_action == "amend":
        from .worker_amendments import amend

        project = resolve_project(args.root, args.data_root)
        project_id = args.project_id or (project or {}).get("project_id")
        if not project_id:
            raise ValueError("registered root or --project-id is required")
        value = amend(
            args.data_root,
            project_id=project_id,
            task_id=args.task_id,
            text=args.text,
            actor=args.actor,
        )
    elif args.worker_action == "clear-policy-review":
        value = clear_policy_review(
            args.root,
            data_root=args.data_root,
            project_id=args.project_id,
            task_id=args.task_id,
            job_id=args.job_id,
            reason=args.reason,
            actor=args.actor,
            controller=args.controller,
            controller_token=args.controller_token,
        )
    elif getattr(args, "enqueue", False) or args.worker_action == "enqueue":
        if args.worker_action == "prepare":
            raise ValueError("prepare and enqueue are separate operations")
        if args.dry_run:
            raise ValueError(
                "--dry-run previews only; remove --dry-run to persist --enqueue"
            )
        if getattr(args, "verify", None):
            raise ValueError(
                "--verify is checked against the controller lease at launch, so it is "
                "not stored in the queue; dispatch directly (without --enqueue)"
            )
        from .dispatch_queue import enqueue

        value = enqueue(
            args.root,
            data_root=args.data_root,
            project_id=args.project_id,
            task_id=args.task_id,
            model=args.model,
            effort=args.effort,
            assignee=args.assignee,
            continuation=args.continuation,
            retry=args.retry,
            timeout_seconds=args.timeout_seconds,
            idle_timeout_seconds=args.idle_timeout_seconds,
            fallback_models=args.fallback_model,
            resume=args.worker_action == "resume",
            resume_job=args.resume_job,
            audience=args.audience,
            priority=args.priority,
            request_id=args.request_id,
            controller=args.controller,
            reassign=args.reassign,
            reassign_actor=args.actor,
            ignore_runtime_requirements=getattr(args, "ignore_runtime_requirements", False),
        )
    else:
        created_card = _card_from_arguments(args)
        value = dispatch(
            args.root,
            data_root=args.data_root,
            project_id=args.project_id,
            task_id=args.task_id,
            model=args.model,
            effort=args.effort,
            assignee=args.assignee,
            dry_run=args.dry_run or args.worker_action == "prepare",
            background=args.background,
            resume=args.worker_action == "resume",
            continuation=args.continuation,
            retry=args.retry,
            controller=args.controller,
            controller_token=args.controller_token,
            audience=args.audience,
            fallback_models=args.fallback_model,
            resume_job=args.resume_job,
            timeout_seconds=args.timeout_seconds,
            idle_timeout_seconds=args.idle_timeout_seconds,
            reassign=args.reassign,
            reassign_actor=args.actor,
            rate_limit_retries=args.rate_limit_retries,
            rate_limit_backoff_seconds=args.rate_limit_backoff_seconds,
            auto_resume_attempts=getattr(args, "auto_resume_attempts", None),
            fresh=args.fresh,
            ignore_failed_update=args.ignore_failed_update,
            cross_family_on_policy_review=args.cross_family_on_policy_review,
            force=getattr(args, "force", False),
            force_reason=getattr(args, "force_reason", None),
            ignore_runtime_requirements=getattr(args, "ignore_runtime_requirements", False),
            create_worktree=not getattr(args, "no_create_worktree", False),
            verify=getattr(args, "verify", None),
            batch=getattr(args, "batch", None),
        )
        if created_card is not None and isinstance(value, dict):
            value = {**value, "card_created": True}
    print(render(value, format=getattr(args, "format", "json"), max_output_bytes=65536))
    return 2 if value.get("status") in {"failed", "interrupted"} else 0


def _run_parser(parser, action):
    parser.set_defaults(
        handler=command,
        worker_action=action,
        **({"enqueue": True} if action == "enqueue" else {}),
    )
    for field in ("project-id", "data-root", "model", "assignee"):
        parser.add_argument("--" + field)
    parser.add_argument("--title", help="create the card first")
    parser.add_argument("--body", help="new card instructions")
    parser.add_argument("--body-file", help="read the --title card's instructions from this file")
    parser.add_argument(
        "--no-create-worktree",
        action="store_true",
        help="refuse instead of creating the card worktree (and running the project recipe) when the card has none",
    )
    parser.add_argument("--root", default=".")
    parser.add_argument("--task-id", required=True)
    parser.add_argument(
        "--effort",
        help="Provider reasoning effort; default high, GLM max, or the effort in an agy model ID; resume retains recorded effort",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        help="Total seconds per attempt; new workers default 86400 (24 h), resume retains recorded budget",
    )
    parser.add_argument(
        "--idle-timeout-seconds",
        type=float,
        help="Seconds without output per attempt; new workers default 5400 (90 min), resume retains recorded budget",
    )
    parser.add_argument("--retry", type=int, default=0)
    parser.add_argument(
        "--rate-limit-retries",
        type=int,
        help=f"Resumes of the same session after a short provider rate limit before any fallback; default {RATE_LIMIT_RETRIES}, 0 disables",
    )
    parser.add_argument(
        "--rate-limit-backoff-seconds",
        type=float,
        help=f"Base backoff between those resumes (doubles, capped at 30 s); default {RATE_LIMIT_BACKOFF_SECONDS}",
    )
    parser.add_argument(
        "--auto-resume-attempts",
        type=int,
        help=f"Automatic resumes of the same session after a rate limit, capacity error or a quota reset within {AUTO_RESUME_HORIZON_SECONDS // 3600} h, once the short resumes are used; the job waits for the provider and stays within --timeout-seconds; not used with fallback models; default {AUTO_RESUME_ATTEMPTS}, 0 disables",
    )
    parser.add_argument(
        "--reassign",
        action="store_true",
        help="Explicitly transfer a non-running card before dispatch; normal owner/creator checks apply",
    )
    parser.add_argument(
        "--actor",
        help="Stable caller for --reassign, distinct from the target --assignee",
    )
    parser.add_argument(
        "--fallback-model",
        action="append",
        default=[],
        help="Explicitly allowed adapter after a transient failure; never used for authentication or policy refusal",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--background", action="store_true")
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Start over on a card that already has a commit or a previous job; otherwise use worker handoff or resume",
    )
    if action == "dispatch":
        parser.add_argument(
            "--batch",
            help=(
                "Batch label shared by cards dispatched for one goal; workers in "
                "a batch see each other's board posts. Defaults to the card's "
                "milestone"
            ),
        )
    parser.add_argument(
        "--ignore-failed-update",
        action="store_true",
        help="Dispatch although the card's last update failed and it may hold old instructions",
    )
    parser.add_argument(
        "--ignore-runtime-requirements",
        action="store_true",
        help=(
            "Start the worker although the launch does not meet the card's --requires; "
            "the override and both runtime samples are recorded on the job"
        ),
    )
    parser.add_argument(
        "--cross-family-on-policy-review",
        action="store_true",
        help="Review cards only: after a provider policy-review, reassign to a model of another family with the handoff context",
    )
    if action != "enqueue":
        parser.add_argument(
            "--enqueue",
            action="store_true",
            help="Persist this dispatch request instead of starting it immediately",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Resume although the last two attempts produced no commits or new evidence; requires --force-reason",
        )
        parser.add_argument(
            "--force-reason",
            help="Why a forced resume is expected to differ; recorded in the change feed",
        )
    parser.add_argument(
        "--request-id",
        help="Stable idempotency key for --enqueue; repeat content is suppressed",
    )
    parser.add_argument(
        "--priority",
        type=int,
        default=100,
        help="Queue priority; lower runs first",
    )
    parser.add_argument(
        "--resume-job",
        help="Original recorded job id, including a primary session preserved before failover",
    )
    parser.add_argument("--controller")
    add_controller_token(parser)
    if action != "enqueue":
        parser.add_argument(
            "--verify",
            action="append",
            help=(
                "Controller only (needs --controller and a lease token): run "
                "NAME=COMMAND in the worker checkout after the job instead of the "
                "integration policy's verify commands; repeatable; a resume reuses "
                "the recorded commands"
            ),
        )
    parser.add_argument("--audience", default="worker")
    parser.add_argument(
        "--continuation",
        default=DEFAULT_CONTINUATION,
    )


def _job_liveness(data, project_id, item, now=None):
    """Process ids, whether they are alive, and how long the job has been silent.

    Read from job.json (the index may predate these fields); a job on another
    host reports `remote`, a job without a recorded pid reports `unknown`.
    """
    from .supervisor import process_state

    job = item
    job_dir = item.get("job_dir") or (
        str(project_data_dir(data, project_id) / "worker-jobs" / item["job_id"])
        if item.get("job_id")
        else None
    )
    if job_dir:
        try:
            job = {**item, **json.loads((Path(job_dir) / "job.json").read_text(encoding="utf-8"))}
        except (OSError, ValueError):
            job = item
    host = job.get("runner_host")
    value = {
        "runner_pid": job.get("runner_pid"),
        "runner": process_state(job.get("runner_pid"), job.get("runner_identity"), host),
        "worker_pid": job.get("worker_pid"),
        "worker": process_state(job.get("worker_pid"), job.get("worker_identity"), host),
    }
    if job_dir:
        try:
            stamp = (Path(job_dir) / "output.jsonl").stat().st_mtime
        except OSError:
            stamp = None
        if stamp is not None:
            current = (now or datetime.now(UTC)).timestamp() if not isinstance(now, (int, float)) else now
            value["last_output_at"] = datetime.fromtimestamp(stamp, UTC).isoformat()
            value["idle_seconds"] = max(0, int(current - stamp))
    if job.get("auto_resume_waiting"):
        value["waiting"] = "auto-resume"
    return value


def _job_items(data, project_id, *, keep=None, without=()):
    """Bounded job history plus current-index jobs that predate it.

    Jobs are read one at a time. `keep(job)` selects the returned ones and
    `without` names fields to leave out, so a caller that needs a few jobs or
    fields does not hold every job's file-read record.
    """
    from .json_stream import object_rows

    items, seen_jobs = [], set()

    def add(item):
        if keep is None or keep(item):
            for field in without:
                item.pop(field, None)
            items.append(item)

    try:
        for _, item in object_rows(_job_history_path(data, project_id)):
            if isinstance(item, dict):
                seen_jobs.add(item.get("job_id"))
                add(item)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        raise ValueError("worker job history is unreadable") from exc
    try:
        for task_id, item in object_rows(
            project_data_dir(data, project_id) / "worker-jobs.json"
        ):
            if isinstance(item, dict) and item.get("job_id") not in seen_jobs:
                add({**item, "task_id": task_id})
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        raise ValueError("worker job index is unreadable") from exc
    return items


def _job_is(*states):
    return lambda item: (item.get("job_status") or item.get("status")) in states


def _iso_age(value, now):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return (now - moment).total_seconds()


def find_lost_jobs(data_root, project_id, *, now=None, ledger=None, items=None):
    """Running jobs whose process is gone and whose newest sign of life is stale.

    Evidence is the runner and worker pid with the recorded start identity,
    and the age of the newest start/heartbeat. A live or remote process, or a
    fresh heartbeat, always keeps a job running. A caller that already loaded
    the project's ledger or its jobs passes them.
    """
    from .execution_lifecycle import LOST_REASONS, job_id_of
    from .supervisor import (
        HEARTBEAT_SECONDS,
        LOST_HEARTBEAT_FACTOR,
        process_state,
    )

    data = Path(data_root or default_data_root())
    now = now or datetime.now(UTC)
    running = _job_is("running")
    if items is None:
        items = _job_items(data, project_id, keep=running, without=("reads",))
    items = [item for item in items if running(item)]
    if not items:
        return []
    if ledger is None:
        from .collaboration_registry import load_ledger_outline

        ledger = load_ledger_outline(data, project_id)
    found = []
    for item in items:
        job_id, task_id = item.get("job_id"), item.get("task_id")
        if not isinstance(job_id, str) or not isinstance(task_id, str):
            continue
        try:
            job = json.loads(
                (project_data_dir(data, project_id) / "worker-jobs" / job_id / "job.json").read_text(
                    encoding="utf-8"
                )
            )
        except (OSError, ValueError):
            job = {}
        binding = ledger.get("execution_bindings", {}).get(task_id, {})
        mine = bool(binding) and job_id_of(binding.get("attempt_id")) == job_id
        states = [
            process_state(
                job.get("runner_pid"), job.get("runner_identity"), job.get("runner_host")
            )
        ]
        if mine:
            states.append(
                process_state(
                    binding.get("pid"), binding.get("process_identity"), binding.get("host_id")
                )
            )
        if {"alive", "remote"} & set(states):
            continue
        stamps = [
            job.get("started_at"),
            item.get("started_at"),
            item.get("dispatched_at"),
            *(
                [binding.get(k) for k in ("bound_at", "started_at", "finished_at")]
                if mine
                else []
            ),
        ]
        if mine:
            # Heartbeats live in the change journal, not in the ledger.
            since = binding.get("event_start_cursor")
            for row in iter_changes(data, project_id=project_id, since=since or 0):
                if (
                    row.get("task_id") == task_id
                    and row.get("event") in {"attempt.started", "attempt.heartbeat"}
                    and job_id_of(row.get("attempt_id")) == job_id
                ):
                    stamps.append(row.get("observed_at"))
        ages = [a for a in (_iso_age(v, now) for v in stamps) if a is not None]
        silent = min(ages) if ages else float("inf")
        allowed = LOST_HEARTBEAT_FACTOR * HEARTBEAT_SECONDS
        if (
            mine
            and binding.get("status") != "running"
            and binding.get("reason") not in LOST_REASONS
        ):
            allowed += 300  # an in-job retry may be waiting out its backoff
        if silent <= allowed:
            continue
        found.append(
            {
                "job_id": job_id,
                "task_id": task_id,
                "assignee": item.get("assignee") or binding.get("assignee"),
                "silent_seconds": None if silent == float("inf") else round(silent),
                "process": states,
                "binding_running": mine and binding.get("status") == "running",
                "attempt_id": binding.get("attempt_id") if mine else job_id,
            }
        )
    return found


def reap_lost_jobs(data_root, project_id, *, now=None, lost=None, ledger=None):
    """Record `lost` jobs: job state, `job.lost`, the attempt binding and capacity."""
    from .controller_lease import finish_reservation
    from .execution_lifecycle import finish_execution, record_job_outcome

    data = Path(data_root or default_data_root())
    lost = (
        find_lost_jobs(data, project_id, now=now, ledger=ledger)
        if lost is None
        else lost
    )
    for row in lost:
        job_dir = project_data_dir(data, project_id) / "worker-jobs" / row["job_id"]
        finished_at = (now or datetime.now(UTC)).isoformat()
        if row["binding_running"]:
            # Ends the attempt, projects the card and journals attempt.finished + job.lost.
            finish_execution(
                data,
                project_id=project_id,
                task_id=row["task_id"],
                assignee=row["assignee"],
                attempt_id=row["attempt_id"],
                status="interrupted",
                return_code=None,
                reason="process-lost",
                finished_at=finished_at,
            )
        else:
            record_job_outcome(
                data,
                project_id,
                row["task_id"],
                attempt_id=row["attempt_id"],
                assignee=row["assignee"],
                status="interrupted",
                reason="process-lost",
                finished_at=finished_at,
            )
        result = {
            "status": "lost",
            "return_code": None,
            "reason": "process-lost",
            "finished_at": finished_at,
        }
        try:
            job = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            _persist_job_terminal(job, result)
        except (OSError, ValueError, KeyError):
            # No job document to update: keep the bounded history truthful.
            _record_job_history(
                {
                    "data_root": str(data),
                    "project_id": project_id,
                    "task_id": row["task_id"],
                    "job_id": row["job_id"],
                    "assignee": row["assignee"],
                },
                "lost",
                result,
            )
        finish_reservation(data, project_id, row["task_id"], row["job_id"])
    return lost


def _reap_reserved_projects(data_root, *, skip_project_id=None, now=None):
    data = Path(data_root or default_data_root())
    projects = data / "projects"
    if not projects.is_dir():
        return
    for context_path in sorted(projects.glob("*/project-context.json")):
        pid = context_path.parent.name
        if pid == skip_project_id:
            continue
        try:
            doc = json.loads(context_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(doc, dict) and doc.get("dispatch_reservations"):
            try:
                reap_lost_jobs(data, pid, now=now)
            except (OSError, ValueError):
                pass


def waiting_for_workers(data_root, project_id, *, lost_ids=None, now=None, items=None):
    """Count running/dispatched jobs and queued dispatch requests for `project_id`."""
    data = Path(data_root or default_data_root())
    if items is None:
        items = _job_items(
            data, project_id, keep=_job_is("running", "dispatched"), without=("reads",)
        )
    if lost_ids is None:
        try:
            lost_ids = {
                row["job_id"]
                for row in find_lost_jobs(data, project_id, now=now, items=items)
            }
        except (OSError, ValueError):
            lost_ids = set()
    active_tasks = set()
    active_count = 0
    for item in items:
        job_status = item.get("job_status") or item.get("status")
        if job_status in {"running", "dispatched"} and item.get("job_id") not in lost_ids:
            active_count += 1
            if item.get("task_id"):
                active_tasks.add(item["task_id"])
    queue_path = project_data_dir(data, project_id) / "dispatch-queue.json"
    if queue_path.exists():
        try:
            queue_doc = json.loads(queue_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            queue_doc = {}
        items = queue_doc.get("items") if isinstance(queue_doc, dict) else None
        if isinstance(items, list):
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                if entry.get("status") in {"queued", "launching"} and entry.get("task_id") not in active_tasks:
                    active_count += 1
                    if entry.get("task_id"):
                        active_tasks.add(entry["task_id"])
    return active_count


def list_jobs(data_root, *, project_id=None, root=".", status=None, since=None, max_results=100, now=None):
    from .channel_capacity import channel_of, channel_summary, load_profiles

    if not 1 <= max_results <= 1000:
        raise ValueError("max-results must be between 1 and 1000")
    cutoff = None
    if since is not None:
        try:
            cutoff = datetime.fromisoformat(since.replace("Z", "+00:00"))
        except (AttributeError, ValueError):
            raise ValueError("since must be a timezone-bearing ISO-8601 timestamp") from None
        if cutoff.tzinfo is None:
            raise ValueError("since requires a timezone")
    if not project_id:
        project = resolve_project(root, data_root)
        if project is None:
            raise ValueError("registered root or project-id is required")
        project_id = project["project_id"]
    data = Path(data_root or default_data_root())
    # A "running" job whose process is gone is recorded as lost (releasing its
    # capacity) before listing; if that cannot be written it is still shown as lost.
    items = _job_items(data, project_id, without=("reads",))
    lost = find_lost_jobs(data, project_id, now=now, items=items)
    try:
        reap_lost_jobs(data, project_id, now=now, lost=lost)
        _reap_reserved_projects(data, skip_project_id=project_id, now=now)
    except (OSError, ValueError):
        pass
    lost_ids = {row["job_id"] for row in lost}
    if lost:
        items = _job_items(data, project_id, without=("reads",))
    profiles = load_profiles(data)
    ended = {"completed", "failed", "interrupted", "blocked", "lost"}
    selected = []
    for item in items:
        if not isinstance(item, dict):
            continue
        task_id = item.get("task_id")
        job_status = item.get("job_status") or item.get("status") or "unknown"
        if item.get("job_id") in lost_ids:
            job_status = "lost"
        if status == "ended" and job_status not in ended:
            continue
        if status not in {None, "ended"} and job_status != status:
            continue
        observed = (
            item.get("finished_at")
            or item.get("dispatched_at")
            or item.get("observed_at")
        )
        if cutoff is not None:
            try:
                if not observed or datetime.fromisoformat(str(observed).replace("Z", "+00:00")) < cutoff:
                    continue
            except (TypeError, ValueError):
                continue
        item_model = item.get("model")
        item_channel = item.get("channel") or (
            channel_of(
                profiles.get(item_model) or {"model": item_model},
                fallback_model=item_model,
            )
            if item_model
            else None
        )
        selected.append(
            {
                "task_id": task_id,
                "job_id": item.get("job_id"),
                "status": job_status,
                "model": item_model,
                "channel": item_channel,
                "assignee": item.get("assignee"),
                "exit_code": item.get("exit_code"),
                "reason": "process-lost" if job_status == "lost" else item.get("reason"),
                "failure_class": item.get("failure_class"),
                "error_excerpt": item.get("error_excerpt"),
                "auto_resume_waiting": item.get("auto_resume_waiting"),
                **(
                    {"kill_guard": item["kill_guard"]}
                    if worker_kill_guard.note(item.get("kill_guard"))
                    else {}
                ),
                **(
                    {"liveness": _job_liveness(data, project_id, item, now)}
                    if job_status in {"running", "dispatched"}
                    else {}
                ),
                "dispatched_at": item.get("dispatched_at"),
                "finished_at": item.get("finished_at"),
                "runtime_env": item.get("runtime_env"),
                "runtime_env_status": (item.get("runtime_env_check") or {}).get(
                    "status"
                ),
                "runtime_requirements": _compact_requirements(
                    item.get("runtime_requirements")
                ),
                **({"usage": item["usage"]} if isinstance(item.get("usage"), dict) else {}),
                **(
                    {"behaviour": item["behaviour"]}
                    if isinstance(item.get("behaviour"), dict)
                    else {}
                ),
            }
        )
    selected.sort(
        key=lambda row: (row.get("finished_at") or row.get("dispatched_at") or "", row["task_id"]),
        reverse=True,
    )
    summary = channel_summary(data, project_id, now=now)
    waiting = waiting_for_workers(
        data, project_id, lost_ids=lost_ids, now=now, items=items
    )
    return {
        "schema_version": "context.worker-jobs/v1alpha1",
        "project_id": project_id,
        "status_filter": status,
        "since": since,
        "items": selected[:max_results],
        "total_items": len(selected),
        "truncated": len(selected) > max_results,
        "waiting_for_workers": waiting,
        "channel_capacity": summary["channel_capacity"],
        "model_capacity": summary["model_capacity"],
        "account_pauses": summary["account_pauses"],
        "model_pauses": summary["model_pauses"],
        "source": "bounded worker-job-history.json plus current worker-jobs.json",
        "metadata_warning": "Legacy jobs absent from bounded history fall back to the current index; inspect unknown jobs by exact job ID.",
    }


DEFAULT_USAGE_SINCE = "7d"
USAGE_GROUPS = ("model", "card", "assignee")
# Keeps the JSON report inside one CLI/MCP output budget.
USAGE_GROUP_LIMIT = 80


def _usage_cutoff(since):
    """The lower bound of a duration (7d, 12h, 90m), an ISO-8601 timestamp or all."""
    from datetime import timedelta

    if since in (None, "", "all"):
        return None
    match = re.fullmatch(r"(\d+)([dhm])", str(since).strip().lower())
    if match:
        seconds = int(match.group(1)) * {"d": 86400, "h": 3600, "m": 60}[match.group(2)]
        return datetime.now(UTC) - timedelta(seconds=seconds)
    try:
        moment = datetime.fromisoformat(str(since).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise ValueError(
            "--since must be a duration such as 7d, 12h or 90m, a timezone-bearing "
            "ISO-8601 timestamp, or all"
        ) from None
    if moment.tzinfo is None:
        raise ValueError("--since requires a timezone")
    return moment


def _read_json(path):
    """One JSON document, or None when it is missing or unreadable."""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _ended_within(item, cutoff):
    """Whether a job record ended, inside the window on its end time."""
    if not isinstance(item, dict) or (item.get("job_status") or item.get("status")) not in job_trace.ENDED:
        return False
    if cutoff is None:
        return True
    try:
        finished = datetime.fromisoformat(str(item.get("finished_at")).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    if finished.tzinfo is None:
        finished = finished.replace(tzinfo=UTC)
    return finished >= cutoff


def _job_trace_from_output(job_dir, job, result, test_commands, data):
    """A finished job's usage and reads read back from its output, or None without output.

    The output is read once for both. A log that Capture cut at its size
    limit yields a partial usage summary: its tokens are a lower bound.
    """
    paths = job_trace.output_files(job_dir)
    if not paths:
        return None
    trace = job_trace.read_output(paths, test_commands=test_commands)
    if not trace.rows:
        return None
    cut = bool(result.get("log_truncated")) or any(
        path.stat().st_size >= job_trace.LOG_CAP_BYTES for path in paths
    )
    rules, rules_source = _delivered_rules(job, Path(job_dir) / "prompt.txt")
    return {
        "usage": job_trace.summarize(
            trace,
            attempt_id=result.get("attempt_id") or job.get("worker_attempt_id"),
            auto_resumes=result.get("auto_resume"),
            background_resumes=result.get("background_resumes"),
            started_at=job.get("started_at"),
            finished_at=job.get("finished_at") or result.get("finished_at"),
            partial=cut,
        ),
        "reads": job_trace.reads_summary(
            trace,
            rules=rules,
            rules_source=rules_source,
            roots=_job_roots({**job, "data_root": data}),
        ),
    }


def _store_job_fields(data, project_id, fields):
    """Put rescanned usage and reads on each job document, the job history and the index."""
    if not fields:
        return
    root = project_data_dir(data, project_id)
    for job_id, (_task_id, stored) in fields.items():
        path = root / "worker-jobs" / str(job_id) / "job.json"
        current = _read_json(path)
        if current is not None:
            _atomic_write(path, {**current, **stored})
    history = _job_history_path(data, project_id)
    with _locked(history):
        rows = _read_json(history) or {}
        for job_id, (_task_id, stored) in fields.items():
            if isinstance(rows.get(job_id), dict):
                rows[job_id] = {**rows[job_id], **stored}
        _atomic_write(history, rows)
    index = root / "worker-jobs.json"
    with _locked(index):
        rows = _read_json(index) or {}
        for job_id, (task_id, stored) in fields.items():
            row = rows.get(task_id)
            if isinstance(row, dict) and row.get("job_id") == job_id:
                rows[task_id] = {**row, **stored}
        _atomic_write(index, rows)


def _rescan_project_traces(data, project_id, items):
    """Usage and reads for ended jobs that store either not yet, each output read once.

    The result is kept on their records. Returns, per job read in this call,
    what it was missing.
    """
    found = {}
    commands = None
    for item in items:
        missing = [
            field for field in ("usage", "reads") if not isinstance(item.get(field), dict)
        ]
        if not missing or not item.get("job_id"):
            continue
        job_dir = project_data_dir(data, project_id) / "worker-jobs" / str(item["job_id"])
        if not job_trace.output_files(job_dir):
            continue
        if commands is None:
            commands = _policy_test_commands(data, project_id)
        job = {"project_id": project_id, **item, **(_read_json(job_dir / "job.json") or {})}
        traced = _job_trace_from_output(
            job_dir, job, _read_json(job_dir / "result.json") or {}, commands, data
        )
        if traced:
            found[item["job_id"]] = (item.get("task_id"), {field: traced[field] for field in missing})
    _store_job_fields(data, project_id, found)
    return {job_id: stored for job_id, (_task_id, stored) in found.items()}


def _rescan_opencodex_usage(data, ended):
    """Attribute ended jobs of all projects in one pass over the request log.

    `ended` holds (project, job, usage); jobs that already have a complete
    attribution are left alone, but keep their requests when a job on the same
    thread overlaps them. Returns the changed usage per (project, job id).
    """
    from . import opencodex_usage
    from .opencodex_failure import read_thread_id

    open_jobs, done = [], []
    for project_id, item, usage in ended:
        if not item.get("job_id"):
            continue
        known = (usage or {}).get("opencodex")
        if isinstance(known, dict) and known.get("complete"):
            done.append((item, usage))
            continue
        folder = project_data_dir(data, project_id) / "worker-jobs" / str(item["job_id"])
        job = _read_json(folder / "job.json")
        if job:
            open_jobs.append((project_id, {**item, **job, "job_dir": str(folder)}, usage))
    found = {}
    by_project = {}
    threads = {read_thread_id(job.get("thread_file")) for _, job, _ in open_jobs} - {None}
    done = [row for row in done if threads and read_thread_id(row[0].get("thread_file")) in threads]
    values = opencodex_usage.attribute(
        [(job, usage) for _, job, usage in open_jobs] + done, limit_bytes=None
    )
    for (project_id, job, usage), value in zip(open_jobs, values):
        if value != usage:
            found[project_id, job["job_id"]] = value
            by_project.setdefault(project_id, {})[job["job_id"]] = (
                job.get("task_id"), {"usage": value},
            )
    for project_id, fields in by_project.items():
        _store_job_fields(data, project_id, fields)
    return found


def _ended_jobs(data, project_id, cutoff, rescan=False):
    """A project's ended jobs inside a window, and what a rescan read for them.

    Each job carries the usage and reads it stores; a rescan reads the output
    of those storing neither once and returns what it found per job id.
    """
    ended = [item for item in _job_items(data, project_id) if _ended_within(item, cutoff)]
    return ended, (_rescan_project_traces(data, project_id, ended) if rescan else {})


def usage_report(
    data_root,
    *,
    project_id=None,
    root=".",
    all_projects=False,
    since=DEFAULT_USAGE_SINCE,
    by="model",
    rescan=False,
):
    """Token usage of ended jobs in a window, grouped by model, card or assignee.

    Jobs that store no usage are counted as such; with rescan their output is
    read once and the result kept on their records, together with what the
    opencodex request log shows for them (opencodex_usage).
    """
    from .controller_wake import selected_projects

    if by not in USAGE_GROUPS:
        raise ValueError("by must be model, card or assignee")
    cutoff = _usage_cutoff(since)
    data = Path(data_root or default_data_root())
    if not project_id and not all_projects:
        project_id = (resolve_project(root, data_root) or {}).get("project_id")
    projects = selected_projects(data, project_id, all_projects)
    found = []
    rescanned = set()
    for selected in projects:
        ended, stored = _ended_jobs(data, selected, cutoff, rescan)
        rescanned.update((selected, job_id) for job_id, fields in stored.items() if "usage" in fields)
        for item in ended:
            usage = item.get("usage")
            if not isinstance(usage, dict):
                usage = stored.get(item.get("job_id"), {}).get("usage")
            found.append((selected, item, usage))
    attributed = _rescan_opencodex_usage(data, found) if rescan else {}
    rescanned.update(attributed)
    records = [
        {
            **item,
            "job_status": item.get("job_status") or item.get("status"),
            "usage": attributed.get((selected, item.get("job_id")), usage),
        }
        for selected, item, usage in found
    ]
    with_usage = [record for record in records if isinstance(record.get("usage"), dict)]
    totals = job_trace.figures(with_usage)
    groups = job_trace.aggregate(with_usage, by=by)
    return {
        "schema_version": job_trace.AGGREGATE_SCHEMA,
        "project_id": None if all_projects else project_id,
        "projects": projects,
        "since": since,
        "by": by,
        "rescanned": len(rescanned),
        "jobs": len(records),
        "jobs_with_usage": totals["jobs_with_usage"],
        "jobs_without_usage": len(records) - totals["jobs_with_usage"],
        "totals": totals,
        "groups": groups[:USAGE_GROUP_LIMIT],
        "groups_total": len(groups),
        **({"groups_truncated": True} if len(groups) > USAGE_GROUP_LIMIT else {}),
    }


def usage_command(args):
    from .planning_api import render

    value = usage_report(
        args.data_root,
        project_id=args.project_id,
        root=args.root,
        all_projects=args.all_projects,
        since=args.since,
        by=args.by,
        rescan=args.rescan,
    )
    if args.format == "text":
        print(job_trace.usage_table(value))
    else:
        print(render(value, format="json", max_output_bytes=65536))
    return 0


_REPORT_DEFAULT_MAX_OUTPUT_BYTES = 8192
_REPORT_VALUE_FLAGS = frozenset(
    {
        "--root",
        "--project-id",
        "--data-root",
        "--task-id",
        "--max-output-bytes",
        "--offset",
        "--file",
        "--format",
        "--task-body-file",
    }
)
_REPORT_LINT_ONLY_FLAGS = ("--file", "--format", "--task-body-file")
_REPORT_READER_ONLY_FLAGS = ("--offset", "--full", "--max-output-bytes")


def _add_report_paging_arguments(reader):
    reader.add_argument(
        "--max-output-bytes", type=int, default=_REPORT_DEFAULT_MAX_OUTPUT_BYTES
    )
    reader.add_argument(
        "--offset",
        type=int,
        default=None,
        help="Character offset from the previous report page; without --offset or --full only a summary page is returned",
    )
    reader.add_argument(
        "--full",
        action="store_true",
        help="Return the complete report or fail explicitly if it exceeds the budget",
    )


def _flag_value(arg_strings, flag):
    prefix = flag + "="
    for idx, token in enumerate(arg_strings):
        if token == flag and idx + 1 < len(arg_strings):
            return arg_strings[idx + 1]
        if token.startswith(prefix):
            return token[len(prefix) :]
    return None


def _has_flag(arg_strings, flags):
    for token in arg_strings:
        if token in flags or any(token.startswith(f + "=") for f in flags):
            return True
    return False


def _first_positional(arg_strings):
    idx = 0
    while idx < len(arg_strings):
        token = arg_strings[idx]
        if token == "--":
            return arg_strings[idx + 1] if idx + 1 < len(arg_strings) else None
        if token in _REPORT_VALUE_FLAGS:
            idx += 2
            continue
        if token.startswith("-"):
            idx += 1
            continue
        return token
    return None


def _has_card_named_lint(arg_strings):
    try:
        data_root = _flag_value(arg_strings, "--data-root")
        root = _flag_value(arg_strings, "--root") or "."
        project_id = _flag_value(arg_strings, "--project-id")
        if not project_id:
            project = resolve_project(root, data_root)
            project_id = (project or {}).get("project_id")
        if not project_id:
            return False
        ledger = _load_ledger(Path(data_root or default_data_root()), project_id)
        return any(item.get("task_id") == "lint" for item in (ledger.get("tasks") or ()))
    except Exception:
        # Unregistered directories or incomplete flags fall back to the subcommand parser.
        return False


def _configure_report_alias(report_alias):
    reader_parser = argparse.ArgumentParser(
        prog=report_alias.prog,
        description="Read an attached final worker report for a card.",
    )
    reader_parser.error = report_alias.error
    reader_parser.set_defaults(handler=command, worker_action="report")
    reader_parser.add_argument("pos_task_id", nargs="?", metavar="task_id")
    reader_parser.add_argument("--task-id", dest="opt_task_id")
    reader_parser.add_argument("--root", default=".")
    reader_parser.add_argument("--project-id")
    reader_parser.add_argument("--data-root")
    _add_report_paging_arguments(reader_parser)

    orig_parse_known_args = report_alias.parse_known_args

    def parse_known_args(args=None, namespace=None):
        tokens = list(sys.argv[1:] if args is None else args)
        first_pos = _first_positional(tokens)
        explicit_task_opt = _flag_value(tokens, "--task-id")
        if first_pos == "lint":
            if _has_flag(tokens, _REPORT_LINT_ONLY_FLAGS) or "-h" in tokens or "--help" in tokens:
                return orig_parse_known_args(tokens, namespace)
            if (
                explicit_task_opt is None
                and not _has_flag(tokens, _REPORT_READER_ONLY_FLAGS)
                and not _has_card_named_lint(tokens)
            ):
                return orig_parse_known_args(tokens, namespace)
        if tokens in (["-h"], ["--help"]):
            return orig_parse_known_args(tokens, namespace)
        parsed, extras = reader_parser.parse_known_args(tokens, namespace)
        pos_id = getattr(parsed, "pos_task_id", None)
        opt_id = getattr(parsed, "opt_task_id", None)
        if pos_id and opt_id and pos_id != opt_id:
            reader_parser.error("conflicting positional task_id and --task-id")
        task_id = opt_id or pos_id
        if not task_id and not extras:
            reader_parser.error("the following arguments are required: task_id (or subcommand: lint)")
        parsed.task_id = task_id
        return parsed, extras

    report_alias.parse_known_args = parse_known_args


def register_cli(commands):
    parser = commands.add_parser(
        "worker", help="Configure adapters, dispatch, resume and read final reports"
    )
    sub = parser.add_subparsers(dest="worker_action", required=True)
    for action in ("dispatch", "resume", "prepare"):
        _run_parser(sub.add_parser(action), action)
    from .stall_monitor import register_cli as register_sweep_cli

    register_sweep_cli(sub)
    stop_parser = sub.add_parser(
        "stop",
        help="Stop a card's running job (controller only); the card can then be handed off or resumed",
    )
    stop_parser.set_defaults(handler=command, worker_action="stop")
    for field in ("project-id", "data-root", "controller"):
        stop_parser.add_argument("--" + field)
    add_controller_token(stop_parser)
    stop_parser.add_argument("--root", default=".")
    stop_parser.add_argument("--task-id", required=True)
    stop_parser.add_argument("--reason", required=True, help="Why the job is stopped; recorded")
    stop_parser.add_argument(
        "--wait-seconds", type=int, default=30, help="How long to wait for the job to end (0-600)"
    )
    stop_parser.add_argument("--format", choices=("json", "brief"), default="json")
    for action in ("verify", "verify-stop"):
        closing = sub.add_parser(action, help="Repeat verification" if action == "verify" else "Request verification stop")
        closing.set_defaults(handler=command, worker_action=action)
        for field in ("project-id", "data-root", "controller"):
            closing.add_argument("--" + field)
        add_controller_token(closing)
        closing.add_argument("--root", default=".")
        closing.add_argument("--task-id", required=True)
        closing.add_argument("--format", choices=("json", "brief"), default="json")
        if action == "verify-stop":
            closing.add_argument("--wait-seconds", type=int, default=30)
            closing.add_argument("--reason")
    amend_parser = sub.add_parser(
        "amend",
        help=(
            "Append a controller amendment to a card; a running worker receives "
            "it on its next Continuity tool call"
        ),
    )
    amend_parser.set_defaults(handler=command, worker_action="amend")
    amend_parser.add_argument("--root", default=".")
    amend_parser.add_argument("--project-id")
    amend_parser.add_argument("--data-root")
    amend_parser.add_argument("--task-id", required=True)
    amend_parser.add_argument("--text", required=True, help="The new requirement")
    amend_parser.add_argument("--actor")
    amend_parser.add_argument("--format", choices=("json", "brief"), default="json")
    handoff_parser = sub.add_parser(
        "handoff",
        help="Continue a card on another model with checkout state, last report and a note",
    )
    handoff_parser.set_defaults(handler=command, worker_action="handoff")
    for field in ("project-id", "data-root", "controller", "actor", "effort"):
        handoff_parser.add_argument("--" + field)
    handoff_parser.add_argument("--root", default=".")
    handoff_parser.add_argument("--task-id", required=True)
    handoff_parser.add_argument(
        "--to-model", required=True, help="Configured adapter that takes over"
    )
    handoff_parser.add_argument(
        "--continuation",
        default="Continue the assigned task; preserve completed progress.",
        help="Instruction for the new model",
    )
    handoff_parser.add_argument(
        "--reason", default="explicit-handoff", help="Recorded in the change log"
    )
    handoff_parser.add_argument("--timeout-seconds", type=float)
    handoff_parser.add_argument("--idle-timeout-seconds", type=float)
    handoff_parser.add_argument("--audience", default="worker")
    add_controller_token(handoff_parser)
    handoff_parser.add_argument(
        "--dry-run", action="store_true", help="Show the handoff context only"
    )
    handoff_parser.add_argument("--background", action="store_true")
    clearance = sub.add_parser(
        "clear-policy-review",
        help="Clear one reviewed false policy-review classification with an audited reason",
    )
    clearance.set_defaults(handler=command, worker_action="clear-policy-review")
    clearance.add_argument("--root", default=".")
    clearance.add_argument("--project-id")
    clearance.add_argument("--data-root")
    clearance.add_argument("--task-id", required=True)
    clearance.add_argument("--job-id", required=True)
    clearance.add_argument("--reason", required=True)
    clearance.add_argument("--actor")
    clearance.add_argument("--controller")
    add_controller_token(clearance)
    from .dispatch_queue import register_cli as register_queue_cli

    register_queue_cli(sub)
    configure_parser = sub.add_parser("configure")
    configure_parser.set_defaults(handler=command)
    configure_parser.add_argument("--data-root")
    configure_parser.add_argument("--model", required=True)
    configure_parser.add_argument(
        "--official-subscription",
        action="store_true",
        help="Declare this adapter uses the native client's official subscription; do not apply that account's quota to unrelated API/gateway routes",
    )
    configure_parser.add_argument(
        "--provider", choices=PROVIDERS, required=True
    )
    configure_parser.add_argument(
        "--profile-provider",
        choices=PROVIDERS,
        help="Owning native client namespace for a custom wrapper; no profile copying",
    )
    for field in ("provider-model", "executable", "argv-json", "resume-argv-json"):
        configure_parser.add_argument("--" + field)
    configure_parser.add_argument(
        "--tier",
        choices=("strong", "standard", "light"),
        help="Capability tier for per-card --min-tier checks; default by model family, else standard",
    )
    configure_parser.add_argument(
        "--account",
        help="Opaque local account label shared by adapters that draw from the same quota pool (empty string clears)",
    )
    configure_parser.add_argument(
        "--account-home",
        help="Owning local config directory for this adapter account; never synchronized or returned by web APIs",
    )
    configure_parser.add_argument(
        "--channel",
        help="Dispatch channel for concurrency gates, e.g. gpt, glm, deepseek, grok, gemini, agclaude, claude (empty string clears to provider+model default)",
    )
    configure_parser.add_argument("--execution-host-json", help="JSON object with ssh_target, config_env, optional path_map and env_forward")
    report = sub.add_parser("report")
    report.set_defaults(handler=command)
    report.add_argument("--task-id", required=True)
    report.add_argument("--root", default=".")
    report.add_argument("--project-id")
    report.add_argument("--data-root")
    _add_report_paging_arguments(report)
    report_alias = commands.add_parser(
        "report",
        help="Read the attached final worker report, or check writing quality with `report lint`",
    )
    report_sub = report_alias.add_subparsers(dest="report_command")
    from .report_writing import register_cli as register_report_writing_cli

    register_report_writing_cli(report_sub)
    if isinstance(report_alias, argparse.ArgumentParser):
        _configure_report_alias(report_alias)
    events = sub.add_parser(
        "events",
        help="Stream started/progress/completed/failed events with resumable cursors",
    )
    events.set_defaults(handler=events_command)
    events.add_argument("--data-root")
    events.add_argument("--project-id")
    events.add_argument("--all-projects", action="store_true")
    events.add_argument("--follow", action="store_true")
    events.add_argument(
        "--since-cursor",
        help="Integer for one project; project:cursor pairs for --all-projects",
    )
    events.add_argument(
        "--since",
        help="Read status changes after this cursor (an integer, project:cursor pairs, or head for the present) and return one batch with next_cursor; a cursor beyond the newest event is refused",
    )
    events.add_argument(
        "--wait",
        type=float,
        help="Wait this many seconds for a status change before returning the batch",
    )
    events.add_argument(
        "--consumer",
        help="Persist the delivered cursor under this data-root consumer name",
    )
    events.add_argument("--max-events", type=int)
    events.add_argument("--poll-seconds", type=float, default=0.5)
    events.add_argument("--max-output-bytes", type=int, default=4096)
    wait = sub.add_parser(
        "wait",
        help="Block (outside any model) until a worker ends, fails, times out, is rate-limited or blocked; run as a background task",
    )
    wait.set_defaults(handler=wait_command)
    wait.add_argument("--data-root")
    wait.add_argument("--project-id")
    wait.add_argument("--all-projects", action="store_true")
    wait.add_argument(
        "--task-id",
        action="append",
        help="Only this task; repeatable. Default: any task in the selected projects",
    )
    wait.add_argument(
        "--since-cursor",
        help="Resume from a stream_cursor printed earlier; default is the current tail",
    )
    wait.add_argument("--timeout-seconds", type=float, default=0, help="0 = no limit")
    wait.add_argument("--max-events", type=int, default=1)
    wait.add_argument("--poll-seconds", type=float, default=0.5)
    jobs = sub.add_parser(
        "jobs", help="List current worker jobs by running/ended state"
    )
    jobs.set_defaults(handler=command, worker_action="jobs")
    jobs.add_argument("--data-root")
    jobs.add_argument("--project-id")
    jobs.add_argument("--root", default=".")
    jobs.add_argument(
        "--status",
        choices=("running", "dispatched", "ended", "completed", "failed", "interrupted", "blocked", "lost"),
    )
    jobs.add_argument("--since", help="ISO-8601 lower bound on the recorded timestamp")
    jobs.add_argument("--max-results", type=int, default=100)
    jobs.add_argument("--format", choices=("brief", "json"), default="json")
    usage = sub.add_parser(
        "usage",
        help="Token usage of ended jobs by model, card or assignee; --rescan reads jobs stored without it",
    )
    usage.set_defaults(handler=usage_command)
    usage.add_argument("--data-root")
    usage.add_argument("--project-id")
    usage.add_argument("--root", default=".")
    usage.add_argument("--all-projects", action="store_true")
    usage.add_argument(
        "--since",
        default=DEFAULT_USAGE_SINCE,
        help="Window on the job's end time: 7d, 12h, 90m, an ISO-8601 timestamp or all",
    )
    usage.add_argument("--by", choices=USAGE_GROUPS, default="model")
    usage.add_argument("--format", choices=("text", "json"), default="text")
    usage.add_argument(
        "--rescan",
        action="store_true",
        help="Read the output of ended jobs in the window that store no usage, and keep it on their records",
    )
    fallback = sub.add_parser(
        "fallback-policy", help="Configure explicit transient-failure model fallbacks"
    )
    fallback.set_defaults(handler=fallback_command)
    fallback.add_argument("--data-root")
    fallback.add_argument("--project-id")
    fallback.add_argument("--root", default=".")
    fallback_group = fallback.add_subparsers(dest="fallback_action", required=True)
    for action in ("show", "set"):
        leaf = fallback_group.add_parser(action)
        leaf.set_defaults(handler=fallback_command)
        leaf.add_argument("--data-root")
        leaf.add_argument("--project-id")
        leaf.add_argument("--root", default=".")
        if action == "set":
            leaf.add_argument("--model", required=True)
            leaf.add_argument("--candidate", action="append", default=[])
            leaf.add_argument("--clear", action="store_true")
    hook = sub.add_parser(
        "completion-hook", help="Configure a non-blocking on-job-end local command"
    )
    hook.set_defaults(handler=completion_hook_command)
    hook.add_argument("--data-root")
    hook.add_argument("--project-id")
    hook.add_argument("--root", default=".")
    hook_group = hook.add_subparsers(dest="hook_action", required=True)
    for action in ("show", "set", "clear"):
        leaf = hook_group.add_parser(action)
        leaf.set_defaults(handler=completion_hook_command)
        leaf.add_argument("--data-root")
        leaf.add_argument("--project-id")
        leaf.add_argument("--root", default=".")
        if action == "set":
            leaf.add_argument("--argv-json", required=True)
    background = sub.add_parser(
        "background-policy",
        help="Choose what happens when a worker ends its turn with its background work running",
    )
    background.set_defaults(handler=background_policy_command)
    background.add_argument("--data-root")
    background.add_argument("--project-id")
    background.add_argument("--root", default=".")
    background_group = background.add_subparsers(dest="background_action", required=True)
    for action in ("show", "set"):
        leaf = background_group.add_parser(action)
        leaf.set_defaults(handler=background_policy_command)
        leaf.add_argument("--data-root")
        leaf.add_argument("--project-id")
        leaf.add_argument("--root", default=".")
        if action == "set":
            leaf.add_argument("--mode", choices=("resume", "nonterminal", "off"))
            leaf.add_argument("--max-resumes", type=int)
            leaf.add_argument("--max-wait-seconds", type=int)
    external = sub.add_parser(
        "external-wait",
        help="Do not wake the controller for a job end that only waits for a queued resume",
    )
    external.set_defaults(handler=external_wait_command)
    external.add_argument("--data-root")
    external.add_argument("--project-id")
    external.add_argument("--root", default=".")
    external_group = external.add_subparsers(dest="wait_action", required=True)
    for action in ("show", "set", "off", "list"):
        leaf = external_group.add_parser(action)
        leaf.set_defaults(handler=external_wait_command)
        leaf.add_argument("--data-root")
        leaf.add_argument("--project-id")
        leaf.add_argument("--root", default=".")
        if action == "list":
            leaf.add_argument("--limit", type=int, default=20)
        if action == "set":
            leaf.add_argument("--queue-file", help="absolute path of the project queue on the state host")
            leaf.add_argument(
                "--pattern",
                action="append",
                help="regex for a registered line; needs {task_id} and a (?P<files>...) group; repeatable",
            )
            leaf.add_argument("--grace-seconds", type=int)
            leaf.add_argument("--max-wait-seconds", type=int)
            leaf.add_argument(
                "--activated-pattern",
                action="append",
                help="regex for the line the queue rewrites once the files exist; starts with ^, needs {task_id}; repeatable",
            )
            leaf.add_argument("--activation-grace-seconds", type=int)
    _run_parser(
        commands.add_parser(
            "dispatch",
            help="Assemble and supervise an explicitly selected worker; --dry-run previews it",
        ),
        "dispatch",
    )


def events_command(args):
    from .collaboration_stream import worker_events_command

    if args.max_events is not None and args.max_events < 1:
        raise ValueError("max-events must be positive")
    if not 1024 <= args.max_output_bytes <= 131072:
        raise ValueError("max-output-bytes must be 1024–131072")
    return worker_events_command(args)


def wait_command(args):
    from .collaboration_stream import worker_wait_command

    if args.max_events < 1:
        raise ValueError("max-events must be positive")
    return worker_wait_command(args)


def fallback_command(args):
    from .worker_policy import fallback_command as command_fallback

    return command_fallback(args)


def completion_hook_command(args):
    from .worker_policy import completion_hook_command as command_hook

    return command_hook(args)


def background_policy_command(args):
    from .worker_policy import background_policy_command as command_background

    return command_background(args)


def external_wait_command(args):
    from .worker_policy import external_wait_command as command_external_wait

    return command_external_wait(args)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "--run-scoped-job":
        raise SystemExit(_run_scoped_job(sys.argv[2], sys.argv[3], json.loads(sys.argv[4])))
    if len(sys.argv) == 3 and sys.argv[1] == "--run-job":
        result = run_job(sys.argv[2])
        print(json.dumps(result))
        raise SystemExit(2 if result.get("status") in {"failed", "interrupted"} else 0)
