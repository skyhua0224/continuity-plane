"""Provider-neutral local executor supervisor.

The supervisor observes processes and projects current-attempt results onto collaboration
cards. It never edits State SQLite or declares a Work accepted/merged.
"""

from __future__ import annotations

import os
import math
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .collaboration_registry import (
    _load_ledger,
    default_data_root,
    iter_changes,
    latest_change_cursor,
    load_task_record,
)
from .execution_outbox import change as _record_change, enqueue
from .execution_lifecycle import (
    bind_execution,
    finish_execution,
    job_id_of,
    record_execution_process,
    record_job_outcome,
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _alive(pid: int) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        pass  # it exists: another user's, or outside this worker's signal scope
    except (OSError, ValueError):
        return False
    # A zombie (exited, not yet reaped by its parent) still answers kill(0).
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state != "Z"


def _process_identity(pid):
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        start = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").rsplit(")", 1)[1].split()[19]
        return boot + ":" + start
    except (OSError, IndexError):
        return None


# run_attempt's heartbeat interval; a job is only judged lost once its newest
# sign of life is older than LOST_HEARTBEAT_FACTOR intervals.
HEARTBEAT_SECONDS = 10
LOST_HEARTBEAT_FACTOR = 2
# How often the worker process is re-sampled for its runtime environment; a
# daemon that demotes it by name does so within seconds of the exec.
RUNTIME_SAMPLE_SECONDS = 5
# Schedulers such as ananicy reclassify a process within seconds of its start,
# so sampling is dense at first and sparse afterwards; only the first sample and
# the samples where something changed are kept, at most RUNTIME_SAMPLES_KEPT.
RUNTIME_DENSE_SECONDS = 60
RUNTIME_SPARSE_SECONDS = 60
RUNTIME_SAMPLES_KEPT = 32
RUNTIME_CHANGE_EVENT_LIMIT = 16


def process_state(pid, identity=None, host_id=None):
    """`alive`, `gone`, `remote` (another host: unknowable) or `unknown` (no pid)."""
    if type(pid) is not int or pid <= 0:
        return "unknown"
    if host_id and host_id != socket.gethostname():
        return "remote"
    if not _alive(pid):
        return "gone"
    current = _process_identity(pid)
    # A recycled pid has a different start time; an unrecorded identity cannot disprove life.
    if identity and current and identity != current:
        return "gone"
    return "alive"


def _git_head(cwd):
    try:
        completed = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--verify", "HEAD"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=2, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return completed.stdout.strip() if completed.returncode == 0 and completed.stdout.strip() else None


def _observed_workspace(pid, fallback=None):
    """Observe the process checkout without treating it as the card's planned worktree.

    An adapter often starts the agent through a wrapper script whose own cwd is
    not a checkout (for example a script that runs from its own directory).
    When the process cwd is not a Git working tree, ``fallback`` (the card
    worktree) is used if it is one. Descendant processes are not searched: an
    agent's helpers (MCP servers, language servers) may sit in unrelated
    repositories. ``observed_source`` says which was used: process or
    card-worktree; ``process_cwd`` keeps the process's own cwd in the latter case.
    """

    observed = {
        "observed_cwd": None,
        "observed_head": None,
        "observed_branch": None,
        "observation_error": None,
        "observed_source": "process",
    }
    try:
        observed["observed_cwd"] = os.readlink(f"/proc/{pid}/cwd")
    except (OSError, ValueError):
        observed["observation_error"] = "process-cwd-unavailable"
    cwd = observed["observed_cwd"]
    if (not cwd or _git_head(cwd) is None) and fallback and _git_head(str(fallback)) is not None:
        if cwd:
            observed["process_cwd"] = cwd
        cwd = str(fallback)
        observed.update(observed_cwd=cwd, observed_source="card-worktree", observation_error=None)
    if not cwd:
        return observed
    for key, argv in (
        ("observed_head", ["git", "-C", cwd, "rev-parse", "--verify", "HEAD"]),
        (
            "observed_branch",
            ["git", "-C", cwd, "symbolic-ref", "--quiet", "--short", "HEAD"],
        ),
    ):
        try:
            completed = subprocess.run(
                argv,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2,
                check=False,
            )
            if completed.returncode == 0 and completed.stdout.strip():
                observed[key] = completed.stdout.strip()[:256]
        except (OSError, subprocess.SubprocessError):
            continue
    return observed


def _idle_diagnostic(tail, idle_seconds):
    """Classify an idle output tail without claiming it proves the wait cause."""

    text = (tail or "")[-4096:].casefold()
    patterns = (
        (r"waiting (?:for|on).{0,80}(?:build|w2-|shared|lock)", "waiting-for-build-lock"),
        (r"(?:build|shared)[-_ ]lock.{0,80}(?:wait|blocked)", "waiting-for-build-lock"),
        (r"flock|fcntl.{0,40}lock|futex", "possible-lock-wait"),
        (r"waiting for (?:another|other) (?:process|worker)", "waiting-for-peer-process"),
    )
    for pattern, reason in patterns:
        if re.search(pattern, text):
            return {
                "idle_seconds": round(float(idle_seconds), 3),
                "idle_reason": reason,
                "idle_evidence": "bounded-output-tail-heuristic; not proof",
            }
    return {
        "idle_seconds": round(float(idle_seconds), 3),
        "idle_reason": "no-output-observed" if idle_seconds >= 1 else "recent-output",
        "idle_evidence": "process-output-observation; no termination by this diagnostic",
    }


STOP_FILE = "stop-requested.json"
STOPPED_REASON = "stopped-by-controller"
# Provider-limit classes worth remembering even when the controller stopped the job.
OBSERVED_LIMIT_CLASSES = frozenset(
    {"rate-limit", "capacity", "quota-exhausted", "authentication", "provider-config"}
)
STOP_GRACE_SECONDS = 10
# A job that ends on a rate limit, capacity or a quota whose reset is near waits
# and resumes the same session itself instead of stopping for the controller.
AUTO_RESUME_CLASSES = frozenset({"rate-limit", "capacity", "quota-exhausted"})
AUTO_RESUME_ATTEMPTS = 3
AUTO_RESUME_HORIZON_SECONDS = 6 * 3600
AUTO_RESUME_BACKOFF_SECONDS = 60
AUTO_RESUME_MAX_BACKOFF_SECONDS = 15 * 60


def _last_line(text):
    """The last nonempty diagnostic line, bounded, when no error event was seen."""
    from .retry_policy import bound_excerpt

    for line in reversed(text.splitlines()):
        if line.strip():
            return bound_excerpt(line)
    return None


def _auto_resume_wait(failure, number, limit, base, horizon, remaining):
    """`(seconds, None)` to wait before automatic resume `number`, else `(None, why)`.

    `why` is None when the failure is not one auto-resume handles at all.
    """
    kind = failure.get("failure_class")
    if kind not in AUTO_RESUME_CLASSES:
        return None, None
    if number > limit:
        return None, f"auto-resume limit reached ({limit})"
    wait = failure.get("retry_after_seconds")
    if wait is None:
        if kind == "quota-exhausted":
            return None, "quota reset time unknown; not waited for"
        wait = min(AUTO_RESUME_MAX_BACKOFF_SECONDS, base * 2 ** (number - 1))
    wait = max(0.0, float(wait))
    if wait > horizon:
        return None, (
            f"provider available in {round(wait)} s, beyond the "
            f"{round(horizon)} s auto-resume horizon"
        )
    if wait >= remaining:
        return None, "the job timeout would expire before the provider is available"
    return wait, None


def _stop_requested(stop_file):
    return bool(stop_file) and os.path.exists(stop_file)


def _terminate(process, grace=STOP_GRACE_SECONDS):
    """SIGTERM the executor's process group, then SIGKILL after the grace period."""
    try:
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        _kill(process)


def _sleep_unless_stopped(seconds, stop_file):
    """Sleep up to seconds; True when a stop request arrived meanwhile."""
    if not stop_file:
        time.sleep(seconds)
        return False
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if _stop_requested(stop_file):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.5, remaining))


def _kill(process):
    try:
        if os.name != "nt":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass


class _OutputTail:
    """Drain partial lines on a daemon reader; keep only a bounded byte tail."""

    def __init__(self, stream, on_output=None):
        self.stream = stream
        self.tail = b""
        self.last_output_at = time.monotonic()
        self.lock = threading.Lock()
        self.on_output = on_output
        self.policy_seen = False
        self.pending = b""
        self.diagnostic = ""
        # The last provider error of the best rank seen (see error_line_excerpt).
        self.error_rank = -1
        self.error_excerpt = None
        self.error_event = ""
        self.drained = False
        # None while a chunk is being worked on; else since when it waits for one.
        self.waiting_since: float | None = time.monotonic()
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _scan(self, line):
        """Judge provider-reported text only; tool output is not evidence."""
        from .retry_policy import error_line_excerpt, policy_refusal, provider_error_text

        decoded = line.decode("utf-8", errors="replace")
        found = error_line_excerpt(decoded)
        if found is not None and found[0] >= self.error_rank:
            with self.lock:
                self.error_rank, self.error_excerpt, self.error_event = found
        text = provider_error_text(decoded)
        if not text:
            return
        with self.lock:
            self.policy_seen |= policy_refusal(text)
            self.diagnostic = (self.diagnostic + text + "\n")[-8192:]

    def _read(self):
        try:
            while chunk := self.stream.read1(4096):
                self.waiting_since = None
                with self.lock:
                    self.tail = (self.tail + chunk)[-4096:]
                    self.last_output_at = time.monotonic()
                self.pending += chunk
                lines = []
                if b"\n" in chunk:
                    *lines, self.pending = self.pending.split(b"\n")
                if len(self.pending) > 1048576:
                    lines.append(self.pending)
                    self.pending = b""
                for line in lines:
                    self._scan(line)
                if self.on_output:
                    try:
                        self.on_output(chunk)
                    except Exception:
                        pass
                self.waiting_since = time.monotonic()
            self.waiting_since = None
            if self.pending:
                self._scan(self.pending)
                self.pending = b""
            finish_attempt = getattr(self.on_output, "finish_attempt", None)
            if finish_attempt is not None:
                try:
                    finish_attempt()
                except Exception:
                    pass
            self.drained = True
        finally:
            self.stream.close()

    def snapshot(self):
        with self.lock:
            text = self.tail.decode("utf-8", errors="replace")
            text = text.encode("utf-8")[-4096:].decode("utf-8", errors="ignore")
            return self.last_output_at, text


def _drain(reader, idle=1.0, limit=60.0):
    """Wait for the reader while it still has output to work through.

    A slow disk can leave it behind the exited process, and a result row not
    read yet (with its stop reason) would be judged as absent. A pipe that a
    child still holds open stays silent and is left after `idle` seconds.
    """
    reader.thread.join(timeout=idle)
    deadline = time.monotonic() + limit
    while not reader.drained and time.monotonic() < deadline:
        since = getattr(reader, "waiting_since", 0.0)
        if since is not None and time.monotonic() - since >= idle:
            break
        if not reader.thread.is_alive():
            break
        reader.thread.join(timeout=0.05)


def run_attempt(
    data_root: Path | str | None,
    *,
    project_id: str,
    task_id: str,
    assignee: str,
    command: list[str],
    attempt_id: str | None = None,
    timeout_seconds: float = 3600,
    idle_timeout_seconds: float = 600,
    heartbeat_seconds: float = 10,
    retry: int = 0,
    retry_delay_seconds: float = 1,
    max_retry_wait_seconds: float = 300,
    resume_command: list[str] | None = None,
    thread_file: str | None = None,
    restart_on_retry: bool = False,
    retry_classes=None,
    model: str | None = None,
    report_file: str | None = None,
    workdir: str | None = None,
    on_output=None,
    rules_digest: str | None = None,
    rules_audience: str = "worker",
    controller: str | None = None,
    event_prefix: str = "attempt",
    command_receipt: list[str] | None = None,
    expected_scope: str | None = None,
    expected_updated_at: str | None = None,
    runtime_requires=(),
    on_runtime_sample=None,
    runtime_sample_seconds: float = RUNTIME_SAMPLE_SECONDS,
    stop_file: str | None = None,
    auto_resume: int = 0,
    auto_resume_command: list[str] | None = None,
    auto_resume_backoff_seconds: float = AUTO_RESUME_BACKOFF_SECONDS,
    auto_resume_horizon_seconds: float = AUTO_RESUME_HORIZON_SECONDS,
    on_auto_resume=None,
    before_auto_resume=None,
    on_process_start=None,
    extra_env=None,
    background_resume_command: list[str] | None = None,
    background_policy: dict[str, Any] | None = None,
    execution_host=False,
    on_process_stop=None,
) -> dict[str, Any]:
    """Run one executor attempt (with in-place retries) under supervision.

    stop_file: when this file appears (``worker stop``), the executor's process
    group gets SIGTERM, then SIGKILL after STOP_GRACE_SECONDS; the attempt ends
    as interrupted with failure_class ``stopped`` and is never retried.

    auto_resume: after the in-place retries, up to this many automatic resumes
    of the recorded session when an attempt fails with rate-limit, capacity, or
    quota-exhausted with a reset within auto_resume_horizon_seconds. Each waits
    the provider's retry-after/reset or an exponential backoff, stays within
    timeout_seconds counted from the first attempt, is recorded on the result
    as ``auto_resume`` and announced as ``attempt.retry-scheduled``; a stop
    file ends the wait. on_auto_resume(entries, waiting) mirrors the state.
    before_auto_resume is a resource gate consulted before any new attempt (in-place retry,
    background continuation or auto-resume); a non-empty return refuses that attempt.
    background_policy: what to do when the executor exits successfully but its
    own background work is still running (see ``background_work``). Without a
    policy nothing is checked. ``resume`` waits for that work (bounded by the
    policy and ``timeout_seconds`` counted from the first attempt) and resumes
    the same session with background_resume_command, whose ``{background_work}``
    placeholder receives the observed state; ``nonterminal`` ends the job as
    interrupted with failure_class ``waiting-on-background``.
    """
    if not command:
        raise ValueError("command is required")
    if not math.isfinite(runtime_sample_seconds) or runtime_sample_seconds <= 0:
        raise ValueError("runtime_sample_seconds must be positive")
    from . import runtime_env

    if any(name not in runtime_env.REQUIREMENTS for name in runtime_requires):
        raise ValueError(
            "runtime_requires must name known requirements: "
            + ", ".join(runtime_env.REQUIREMENTS)
        )
    if any(
        not math.isfinite(value) or value <= 0
        for value in (timeout_seconds, idle_timeout_seconds, heartbeat_seconds)
    ):
        raise ValueError("timeouts must be positive")
    if type(retry) is not int or not 0 <= retry <= 10:
        raise ValueError("retry must be an integer between 0 and 10")
    if any(
        not math.isfinite(v) or v < 0
        for v in (retry_delay_seconds, max_retry_wait_seconds)
    ):
        raise ValueError("retry waits must be finite and non-negative")
    if type(auto_resume) is not int or not 0 <= auto_resume <= 10:
        raise ValueError("auto_resume must be an integer between 0 and 10")
    if any(
        not math.isfinite(v) or v < 0
        for v in (auto_resume_backoff_seconds, auto_resume_horizon_seconds)
    ):
        raise ValueError("auto-resume waits must be finite and non-negative")
    if auto_resume and not (auto_resume_command or resume_command):
        raise ValueError("auto_resume requires a resume argv with {thread_id} and a thread file")
    if auto_resume_command and (
        not thread_file
        or not all(isinstance(v, str) and v for v in auto_resume_command)
        or not any("{thread_id}" in v for v in auto_resume_command)
    ):
        raise ValueError("auto-resume argv must contain {thread_id} and needs a thread file")
    if retry and not resume_command and not restart_on_retry:
        raise ValueError(
            "retry requires --resume-argv-json with --thread-file, or explicit --restart-on-retry"
        )
    if resume_command and (
        not thread_file
        or not isinstance(resume_command, list)
        or not all(isinstance(v, str) and v for v in resume_command)
        or not any("{thread_id}" in v for v in resume_command)
    ):
        raise ValueError(
            "resume requires string argv with {thread_id} and --thread-file"
        )
    from .retry_policy import classify, resume_argv
    from .opencodex_failure import lookup as opencodex_lookup, read_thread_id
    from . import background_work

    background = (
        background_work.normalize_policy(background_policy)
        if background_policy is not None
        else None
    )
    if background_resume_command is not None and (
        not thread_file
        or not isinstance(background_resume_command, list)
        or not all(isinstance(v, str) and v for v in background_resume_command)
        or not any("{thread_id}" in v for v in background_resume_command)
    ):
        raise ValueError(
            "background resume requires string argv with {thread_id} and a thread file"
        )
    background_resumes: list[dict[str, Any]] = []
    transient_retries = 0
    job_started = time.monotonic()

    root = Path(data_root or default_data_root())
    from .git_guard import prepare as prepare_git_guard
    from . import worker_kill_guard

    git_guard_dir = prepare_git_guard(root, project_id)
    from .project_context import worker_kill_guard_setting

    kill_guard: dict[str, str] = {}
    kill_guard_warning = None
    try:
        card = (load_task_record(root, project_id=project_id, task_id=task_id) or {}).get("details")
        guarded = worker_kill_guard_setting(root, project_id, card, os.environ)
    except (OSError, ValueError) as exc:
        guarded = worker_kill_guard.enabled(os.environ)
        kill_guard_warning = "The kill guard setting could not be read: " + str(exc)[:300]
    from . import commit_fetch_back

    delivery_baseline = delivery_since = None
    base_attempt = attempt_id or f"attempt-{uuid.uuid4().hex[:16]}"
    last_result: dict[str, Any] = {}
    retry_wait = 0.0
    current_command = list(command)
    auto_resumes: list[dict[str, Any]] = []
    active_seconds = 0.0
    # In-place retries first, then automatic resumes and background
    # resumes; attempt ids keep the `-retry-N` suffix so every attempt
    # still maps to this job.
    extra = background["max_resumes"] if background else 0
    for retry_number in range(retry + auto_resume + extra + 1):
        current_attempt = (
            base_attempt
            if retry_number == 0
            else f"{base_attempt}-retry-{retry_number}"
        )
        try:
            bind_execution(
                root,
                project_id=project_id,
                task_id=task_id,
                assignee=assignee,
                attempt_id=current_attempt,
                expected_previous=last_result.get("attempt_id")
                if retry_number
                else None,
                require_idle=True,
                expected_scope=expected_scope,
                expected_updated_at=expected_updated_at if retry_number == 0 else None,
                model=model,
            )
            from .json_stream import trim_process_memory

            trim_process_memory()
        except ValueError as exc:
            if retry_number:
                last_result["retry_stopped"] = str(exc)
                _close_abandoned_retry(root, project_id, task_id, assignee, last_result, event_prefix)
                break
            raise
        except OSError:
            if expected_scope is not None:
                raise  # A prepared worker must not run an unvalidated task snapshot.
            enqueue(
                root,
                project_id,
                "attempt.bind",
                task_id,
                assignee=assignee,
                attempt_id=current_attempt,
            )
        started = time.monotonic()
        attempt_started_ms = int(time.time() * 1000)
        started_wall = time.time()
        host_id = socket.gethostname()
        runtime_samples: list[dict[str, Any]] = []
        runtime_latest: dict[str, Any] | None = None
        runtime_check: dict[str, Any] | None = None
        runtime_changes = 0
        runtime_unmet_reported = False
        runtime_sampling_error = None
        try:
            from .persistent_storage import job_temp, workspace

            work_root, _storage = workspace(root)
            temp = (
                job_temp(work_root, job_id_of(current_attempt), project_id=project_id)
                or work_root
            )
            if delivery_baseline is None:  # after the pre-launch checks, once
                delivery_since = time.time()
                delivery_baseline = commit_fetch_back.run_baseline(
                    root, project_id, task_id, workdir
                )
            env = {
                # Read-only git (status) must not leave an index.lock behind
                # when a worker is killed; a value the user set wins below.
                "GIT_OPTIONAL_LOCKS": "0",
                **{
                    key: value for key, value in os.environ.items()
                    if key not in {"CONTINUITY_CONTROLLER_TOKEN", "CONTINUITY_CONTROLLER_TOKEN_FILE"}
                },
                "PATH": os.pathsep.join(
                    [
                        *([str(git_guard_dir)] if git_guard_dir else []),
                        str(Path(sys.executable).parent),
                        os.environ.get("PATH", ""),
                    ]
                ),
                "CONTINUITY_ASSIGNEE": assignee,
                "CONTINUITY_TASK_ID": task_id,
                "CONTINUITY_JOB_ID": job_id_of(current_attempt),
                # A callable is resolved only now, after every pre-launch check.
                **((extra_env() if callable(extra_env) else extra_env) or {}),
                "CONTINUITY_PROJECT_ID": project_id,
                "CONTINUITY_DATA_ROOT": str(root.resolve()),
                "CONTINUITY_ROLE": rules_audience,
                "CONTINUITY_RULES_AUDIENCE": rules_audience,
                **(
                    {
                        "CONTINUITY_WORK_ROOT": str(work_root),
                        "TMPDIR": str(temp),
                        "TMP": str(temp),
                        "TEMP": str(temp),
                    }
                    if work_root
                    else {}
                ),
                **({"CONTINUITY_CONTROLLER": controller} if controller else {}),
            }
            # The resolved choice, which mirror scripts forward to their host.
            env.pop(worker_kill_guard.SWITCH, None)
            if guarded:
                env[worker_kill_guard.SWITCH] = "on"
            launch, kill_guard, report = worker_kill_guard.prepare(current_command, env, workdir)
            try:
                process = subprocess.Popen(
                    launch,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=(os.name != "nt"),
                    cwd=workdir,
                    stdin=subprocess.DEVNULL,
                    env=env,
                    pass_fds=report[1:] if report else (),
                )
            finally:
                kill_guard = worker_kill_guard.confirm(kill_guard, report)
            if kill_guard_warning:
                kill_guard = {**kill_guard, "warning": kill_guard_warning}
            if on_process_start is not None:
                try:
                    on_process_start(
                        {
                            "worker_pid": process.pid,
                            "worker_identity": _process_identity(process.pid),
                            "worker_attempt_id": current_attempt,
                            "worker_started_at": _now(),
                            "kill_guard": kill_guard,
                        }
                    )
                except Exception:
                    pass  # a failing mirror never stops the job
        except OSError as exc:
            reason = f"spawn-error:{type(exc).__name__}"
            projection = _safe_finish(
                root,
                project_id=project_id,
                task_id=task_id,
                assignee=assignee,
                attempt_id=current_attempt,
                status="failed",
                return_code=1,
                reason=reason,
                host_id=host_id,
                event_prefix=event_prefix,
            )
            return {
                "attempt_id": current_attempt,
                "status": "failed",
                "return_code": 1,
                "reason": reason,
                **projection,
            }

        def observe_runtime(elapsed: float):
            """Sample the worker; journal drift and unmet requirements; notify the caller."""
            nonlocal runtime_check, runtime_changes, runtime_unmet_reported, runtime_latest
            previous = runtime_latest
            current = runtime_env.compact(
                runtime_env.sample(process.pid, probe_netns=previous is None)
            )
            if previous is not None:
                # The namespace probe ran once, on the first sample; carry it.
                for name in ("netns", "netns_error"):
                    if previous.get(name) is not None:
                        current[name] = previous[name]
                unknown = [name for name in runtime_env.OBSERVED if current.get(name) is None]
                if unknown:
                    current["unknown"] = unknown
                else:
                    current.pop("unknown", None)
            drift = runtime_env.changed(previous, current)
            check = runtime_env.check(current, runtime_requires)
            notable = previous is None or drift or check != runtime_check
            runtime_latest = {"elapsed_seconds": round(elapsed, 3), **current}
            if previous is None or drift:
                runtime_samples.append(runtime_latest)
                if len(runtime_samples) > RUNTIME_SAMPLES_KEPT:
                    del runtime_samples[1]
            job_fields = (
                {"job_id": job_id_of(current_attempt)}
                if event_prefix == "attempt"
                else {}
            )
            if drift:
                runtime_changes += 1
                if runtime_changes <= RUNTIME_CHANGE_EVENT_LIMIT:
                    _record_change(
                        root,
                        project_id,
                        event_prefix + ".runtime-env-changed",
                        task_id,
                        attempt_id=current_attempt,
                        assignee=assignee,
                        pid=process.pid,
                        elapsed_seconds=round(elapsed, 3),
                        runtime_env=current,
                        drift=drift,
                        **job_fields,
                    )
            if check["status"] == "unmet" and not runtime_unmet_reported:
                runtime_unmet_reported = True
                _record_change(
                    root,
                    project_id,
                    event_prefix + ".runtime-env-unmet",
                    task_id,
                    attempt_id=current_attempt,
                    assignee=assignee,
                    pid=process.pid,
                    elapsed_seconds=round(elapsed, 3),
                    runtime_env=current,
                    requires=list(runtime_requires),
                    reason=", ".join(row["requirement"] for row in check["unmet"]),
                    unmet=check["unmet"],
                    **job_fields,
                )
            runtime_check = check
            if on_runtime_sample is not None and notable:
                on_runtime_sample(list(runtime_samples), check)

        runtime_last_sample = started
        try:
            observe_runtime(0.0)
        except (OSError, ValueError, KeyError) as exc:
            runtime_sampling_error = "runtime environment sampling failed: " + str(exc)[:300]
        process_identity = _process_identity(process.pid)
        workspace_observation = _observed_workspace(process.pid, workdir)
        runtime_tracking_error = None
        try:
            record_execution_process(
                root,
                project_id=project_id,
                task_id=task_id,
                attempt_id=current_attempt,
                pid=process.pid,
                host_id=host_id,
                process_identity=process_identity,
                **workspace_observation,
            )
            trim_process_memory()
        except (OSError, ValueError) as exc:
            # Process observation is diagnostic metadata. It must not turn a
            # successfully spawned worker into a failed launch.
            runtime_tracking_error = (
                "execution process metadata unavailable: " + str(exc)[:300]
            )
        reader = _OutputTail(process.stdout, on_output)
        status = "failed"
        reason = None
        last_heartbeat = started
        return_code = 1
        try:
            _record_change(
                root,
                project_id,
                event_prefix + ".started",
                task_id,
                attempt_id=current_attempt,
                assignee=assignee,
                command=(
                    command_receipt
                    if retry_number == 0 and command_receipt
                    else current_command
                ),
                model=model,
                rules_digest=rules_digest,
                rules_audience=rules_audience,
                pid=process.pid,
                retry=retry_number,
                process_identity=process_identity,
                started_at=_now(),
                host_id=host_id,
                storage=_storage,
                **workspace_observation,
                **(
                    {"runtime_tracking_error": runtime_tracking_error}
                    if runtime_tracking_error
                    else {}
                ),
                **({"runtime_env": runtime_latest} if runtime_latest else {}),
                **({"runtime_env_check": runtime_check} if runtime_check else {}),
            )
            while process.poll() is None:
                now = time.monotonic()
                interval = (
                    runtime_sample_seconds
                    if now - started < RUNTIME_DENSE_SECONDS
                    else max(runtime_sample_seconds, RUNTIME_SPARSE_SECONDS)
                )
                if now - runtime_last_sample >= interval:
                    runtime_last_sample = now
                    try:
                        observe_runtime(now - started)
                    except (OSError, ValueError, KeyError) as exc:
                        runtime_sampling_error = (
                            "runtime environment sampling failed: " + str(exc)[:300]
                        )
                if now - last_heartbeat >= heartbeat_seconds:
                    sampled = _observed_workspace(process.pid, workdir)
                    if sampled.get("observed_cwd"):
                        workspace_observation = sampled
                    output_at, output_tail = reader.snapshot()
                    idle_metrics = _idle_diagnostic(
                        output_tail, max(0.0, now - output_at)
                    )
                    _record_change(
                        root,
                        project_id,
                        event_prefix + ".heartbeat",
                        task_id,
                        attempt_id=current_attempt,
                        assignee=assignee,
                        pid=process.pid,
                        elapsed_seconds=round(now - started, 3),
                        **workspace_observation,
                        **idle_metrics,
                    )
                    last_heartbeat = now
                if _stop_requested(stop_file):
                    reason = STOPPED_REASON
                    status = "interrupted"
                    if on_process_stop is not None:
                        try:
                            on_process_stop()
                        except Exception:
                            pass
                    _terminate(process)
                    break
                if now - started >= timeout_seconds:
                    reason = "timeout"
                    status = "interrupted"
                    if on_process_stop is not None:
                        try:
                            on_process_stop()
                        except Exception:
                            pass
                    _kill(process)
                    break
                if now - reader.snapshot()[0] >= idle_timeout_seconds:
                    reason = "no-output-timeout"
                    status = "interrupted"
                    if on_process_stop is not None:
                        try:
                            on_process_stop()
                        except Exception:
                            pass
                    _kill(process)
                    break
                time.sleep(min(0.1, heartbeat_seconds))
            return_code = process.wait()
            if workspace_observation.get("observed_cwd"):
                # The process has exited: refresh HEAD in its last observed
                # checkout without inventing a new process cwd.
                checkout = workspace_observation["observed_cwd"]
                try:
                    final_head = subprocess.run(
                        ["git", "-C", checkout, "rev-parse", "--verify", "HEAD"],
                        capture_output=True, text=True, timeout=2, check=False,
                    )
                    if final_head.returncode == 0:
                        workspace_observation["observed_head"] = final_head.stdout.strip()
                except (OSError, subprocess.SubprocessError):
                    pass
            if status == "failed" and return_code == 0:
                status = "completed"
            elif status == "failed" and return_code < 0:
                status = "interrupted"
                reason = reason or f"signal:{-return_code}"
            elif status == "failed":
                reason = reason or f"exit:{return_code}"
        except KeyboardInterrupt:
            status = "interrupted"
            reason = "supervisor-interrupted"
            _kill(process)
            return_code = process.wait()
        except OSError:
            status = "interrupted"
            reason = "supervisor-io-error"
            _kill(process)
            return_code = process.wait()
        finally:
            _drain(reader)
            # The whole job so far, for the terminal event and the controller wake.
            usage = None
            usage_brief = getattr(on_output, "usage_brief", None)
            if callable(usage_brief):
                try:
                    usage = usage_brief(
                        current_attempt, time.monotonic() - job_started
                    )
                except Exception:  # informational; the attempt result stands
                    usage = None
            active_seconds += time.monotonic() - started
            # A refusal or a full context window ends a turn without is_error.
            stop_failure = getattr(on_output, "stop_failure", None)
            if status == "completed" and (
                stop_failure
                or getattr(on_output, "terminal_failure", None)
                or getattr(on_output, "policy_seen", False)
            ):
                status = "failed"
                reason = "provider-reported-failure"
            policy_seen = reader.policy_seen or getattr(on_output, "policy_seen", False)
            diagnostic_text = (
                reader.diagnostic
                + "\n"
                + (getattr(on_output, "terminal_failure", None) or "")
            )
            if policy_seen:
                # Keep the original provider text and add a strong marker. The
                # previous hard-coded replacement discarded a simultaneous
                # usage-limit signal and misclassified resumable quota errors.
                diagnostic_text += "\ncyber_policy"
            # A structured provider error is the authority on whether the
            # adapter's configuration was refused.
            error_rank = getattr(reader, "error_rank", -1)
            failure = (
                classify(
                    diagnostic_text,
                    config_text=getattr(reader, "error_event", "") if error_rank >= 2 else None,
                    opencodex_evidence=(
                        opencodex_lookup(
                            read_thread_id(thread_file),
                            attempt_started_ms,
                            int(time.time() * 1000),
                        )
                        if thread_file else None
                    ),
                )
                if status != "completed"
                else {}
            )
            if execution_host and status == "failed" and return_code == 255:
                failure = {
                    "failure_class": "disconnect",
                    "retryable": False,
                    "guidance": "The execution host SSH connection was lost; inspect the remote job before retrying.",
                }
                reason = "execution-host-disconnected"
            if status == "failed":
                excerpt = getattr(reader, "error_excerpt", None) or _last_line(
                    diagnostic_text.replace("\ncyber_policy", "")
                )
                if excerpt:
                    failure["error_excerpt"] = excerpt
            # The stop reason says how the turn ended, so it names the failure
            # in place of a guess from the text; a policy review stays one. Not
            # retryable, and no class that pauses a model or an account.
            if (
                status == "failed"
                and stop_failure
                and failure.get("failure_class") != "policy-review"
            ):
                stop_reason, failure_class, message = stop_failure
                reason = f"stop-reason:{stop_reason}"
                original = failure.get("error_excerpt")
                failure = {
                    "failure_class": failure_class,
                    "retryable": False,
                    "guidance": message,
                    "error_excerpt": message + (f" ({original})" if original else ""),
                }
            if failure.get("failure_class") == "policy-review":
                reason = "provider-policy-review"
            if failure.get("failure_class") in {"policy-review", "quota-exhausted"}:
                # Show the provider's own words, not only our classification.
                message = diagnostic_text.replace("\ncyber_policy", "").strip()
                if message:
                    failure["provider_message"] = message[-1000:]
            elif not reader.drained:
                failure.update(
                    failure_class="output-incomplete",
                    retryable=False,
                    safety_review_required=True,
                    guidance="Output was not completely drained; inspect the original attempt before any replay",
                )
            if reason == STOPPED_REASON:
                seen = failure.get("failure_class")
                limit = None
                if seen in OBSERVED_LIMIT_CLASSES:
                    # Often why the controller stopped it (a model at capacity
                    # for hours); keep it so quota reports see the signal.
                    limit = {
                        "failure_class": seen,
                        "excerpt": getattr(reader, "error_excerpt", None)
                        or _last_line(diagnostic_text.replace("\ncyber_policy", "")),
                        "available_at": failure.get("available_at"),
                    }
                failure = {
                    "failure_class": "stopped",
                    "retryable": False,
                    "guidance": "Stopped by the controller; continue with worker handoff or resume",
                    **({"observed_limit": limit} if limit else {}),
                }
            attached_report = None
            if report_file:
                try:
                    from .delivery_records import read_report

                    file = Path(report_file)
                    if file.stat().st_mtime < started_wall:
                        raise ValueError("report predates this attempt")
                    from .report_facts import annotate_report

                    attached_report = annotate_report(
                        read_report(file),
                        workspace_observation.get("observed_cwd") or workdir,
                        data_root=root,
                        project_id=project_id,
                    )
                except (OSError, ValueError, UnicodeError) as exc:
                    failure["report_error"] = str(exc)[:256]
            background_evidence = None
            background_continue = False
            background_leftovers = None
            if (
                background
                and background["mode"] != "off"
                and status == "completed"
                and not failure.get("failure_class")
            ):
                try:
                    background_evidence = background_work.assess(
                        process.pid,
                        pending=getattr(on_output, "pending_background", None),
                        report_text=(attached_report or {}).get("text"),
                    )
                except OSError:
                    background_evidence = None
            if background_evidence is not None and not background_evidence["actionable"]:
                # Leftover processes with a final report: noted, not acted on.
                background_leftovers = background_evidence["processes"]
                background_evidence = None
            # One resource-gate reading per decision, shared by in-place retry,
            # background continuation and auto-resume: none may start a new
            # attempt while the gate (e.g. disk headroom) refuses.
            gate_reading = []

            def resource_gate_stop():
                if before_auto_resume is None:
                    return None
                if not gate_reading:
                    try:
                        gate_reading.append(before_auto_resume() or None)
                    except (OSError, ValueError) as exc:
                        gate_reading.append(f"resource gate could not be evaluated: {exc}")
                return gate_reading[0]

            if background_evidence is not None:
                background_continue = bool(
                    background_evidence["observed_running"]
                    and background["mode"] == "resume"
                    and len(background_resumes) < background["max_resumes"]
                    and background_resume_command
                    and time.monotonic() - job_started < timeout_seconds
                    and not resource_gate_stop()
                )
                status = "interrupted"
                reason = background_work.FAILURE_CLASS
                failure = {
                    **failure,
                    **background_work.nonterminal(
                        background_evidence,
                        policy=background,
                        resumes=len(background_resumes),
                        continuing=background_continue,
                        resumable=bool(background_resume_command),
                        project_id=project_id,
                        task_id=task_id,
                    ),
                }
            # Decide before journaling whether this failure ends the job: only
            # a retry that will really start is `attempt.retrying`, not terminal.
            # retry_classes narrows which transient classes may be retried in place.
            may_retry = (
                transient_retries < retry
                and status == "failed"
                and bool(failure.get("retryable"))
                and (retry_classes is None or failure.get("failure_class") in retry_classes)
            )
            delay = None
            retry_stop = None
            current_command = None
            if may_retry:
                delay = failure.get("retry_after_seconds")
                if delay is None:
                    delay = min(30, retry_delay_seconds * (2**transient_retries))
                if retry_wait + delay > max_retry_wait_seconds:
                    retry_stop = "retry wait budget exceeded"
                elif gate_stop := resource_gate_stop():
                    retry_stop = gate_stop
                else:
                    try:
                        current_command = (
                            resume_argv(resume_command, thread_file)
                            if resume_command
                            else list(command)
                        )
                    except (OSError, ValueError, UnicodeError) as exc:
                        retry_stop = f"resume unavailable: {exc}"
            retrying = (may_retry and retry_stop is None) or background_continue
            auto_entry = None
            auto_stop = None
            if not retrying and status == "failed" and auto_resume:
                wait, auto_stop = _auto_resume_wait(
                    failure,
                    len(auto_resumes) + 1,
                    auto_resume,
                    auto_resume_backoff_seconds,
                    auto_resume_horizon_seconds,
                    timeout_seconds - (time.monotonic() - job_started),
                )
                if wait is not None and (gate_stop := resource_gate_stop()):
                    auto_stop = gate_stop
                    wait = None
                if wait is not None:
                    try:
                        current_command = resume_argv(
                            auto_resume_command or resume_command, thread_file
                        )
                    except (OSError, ValueError, UnicodeError) as exc:
                        auto_stop = f"resume unavailable: {exc}"
                    else:
                        delay = wait
                        retry_stop = None
                        retrying = True
                        scheduled = datetime.now(UTC)
                        auto_entry = {
                            "attempt": len(auto_resumes) + 1,
                            "reason": failure.get("failure_class"),
                            "waited_seconds": round(wait, 3),
                            "at": scheduled.isoformat(),
                            "resume_at": datetime.fromtimestamp(
                                scheduled.timestamp() + wait, UTC
                            ).isoformat(),
                            "after_attempt_id": current_attempt,
                            **(
                                {"error_excerpt": failure["error_excerpt"]}
                                if failure.get("error_excerpt")
                                else {}
                            ),
                        }
                        auto_resumes.append(auto_entry)
            # Checked before the terminal record so its wake carries the warning.
            gap = None
            if not retrying:
                gap = commit_fetch_back.job_delivery_gap(
                    root,
                    project_id,
                    task_id,
                    observed=workspace_observation,
                    baseline=delivery_baseline,
                    text=(attached_report or {}).get("text"),
                    before_fetch=True,
                    since=delivery_since,
                )
                attached_report = commit_fetch_back.with_warning(attached_report, gap)
            projection = _safe_finish(
                root,
                project_id=project_id,
                task_id=task_id,
                attempt_id=current_attempt,
                assignee=assignee,
                pid=process.pid,
                host_id=host_id,
                status=status,
                return_code=return_code,
                reason=reason,
                retrying=retrying,
                **({"resume_at": auto_entry["resume_at"]} if auto_entry else {}),
                output_tail=reader.snapshot()[1],
                elapsed_seconds=round(time.monotonic() - started, 3),
                **({"usage": usage} if usage else {}),
                model=model,
                report=attached_report,
                event_prefix=event_prefix,
                **({"commit_warning": commit_fetch_back.warning_line(gap)} if gap else {}),
                **workspace_observation,
                **(
                    {"runtime_tracking_error": runtime_tracking_error}
                    if runtime_tracking_error
                    else {}
                ),
                **({"runtime_env": runtime_latest} if runtime_latest else {}),
                **({"runtime_env_check": runtime_check} if runtime_check else {}),
                **(
                    {"runtime_sampling_error": runtime_sampling_error}
                    if runtime_sampling_error
                    else {}
                ),
                **failure,
            )
        last_result = {
            "attempt_id": current_attempt,
            "status": status,
            "return_code": return_code,
            "reason": reason,
            "active_seconds": round(active_seconds, 3),
            "storage": _storage,
            "kill_guard": kill_guard,
            "delivery_baseline": delivery_baseline,
            **({"undelivered": gap} if gap else {}),
            **workspace_observation,
            **({"runtime_env": runtime_latest} if runtime_latest else {}),
            **({"runtime_env_samples": runtime_samples} if runtime_samples else {}),
            **({"runtime_env_check": runtime_check} if runtime_check else {}),
            **(
                {"runtime_tracking_error": runtime_tracking_error}
                if runtime_tracking_error
                else {}
            ),
            **(
                {"runtime_sampling_error": runtime_sampling_error}
                if runtime_sampling_error
                else {}
            ),
            **projection,
            **failure,
            **({"background_resumes": list(background_resumes)} if background_resumes else {}),
            **({"background_leftovers": background_leftovers} if background_leftovers else {}),
        }
        if auto_resumes:
            last_result["auto_resume"] = [dict(entry) for entry in auto_resumes]
        if auto_stop and not retrying:
            last_result["auto_resume_stopped"] = auto_stop
        if status == "failed" and failure.get("failure_class") == "provider-config":
            last_result["next_actions"] = _provider_config_actions(
                project_id, task_id, model, failure.get("error_excerpt")
            )
        if status == "failed" and failure.get("failure_class") in {
            "rate-limit",
            "quota-exhausted",
            "capacity",
            "gateway",
            "upstream-reset",
        }:
            if not may_retry and auto_entry is None:
                last_result["retry_exhausted"] = transient_retries >= retry
                last_result["next_actions"] = [
                    {
                        "kind": "explicit-new-session",
                        "command": [
                            "continuity",
                            "dispatch",
                            "--project-id",
                            project_id,
                            "--task-id",
                            task_id,
                            "--assignee",
                            assignee,
                            *(["--model", model] if model else []),
                        ],
                        "note": "Review current rules, card and existing work first; do not repeat completed steps. A different model needs an explicit authorized reassignment/handoff.",
                    }
                ]
                if failure.get("failure_class") in {"rate-limit", "quota-exhausted"}:
                    last_result["next_actions"] = [
                        {
                            "kind": "wait-for-availability",
                            "available_at": failure.get("available_at"),
                            "command": [
                                "continuity",
                                "quota",
                                "report",
                                "--project-id",
                                project_id,
                            ],
                            "note": "Honor provider retry-after/cooldown; a new thread does not reset quota. Consider another model only through an explicitly authorized handoff.",
                        }
                    ]
        if not retrying:
            if retry_stop:
                last_result["retry_stopped"] = retry_stop
            break
        if background_continue:
            current_command, stop = _await_background(
                root,
                project_id,
                task_id,
                current_attempt,
                process.pid,
                background_evidence,
                budget=min(
                    background["max_wait_seconds"],
                    max(0.0, job_started + timeout_seconds - time.monotonic()),
                ),
                job_deadline=job_started + timeout_seconds,
                stop_file=stop_file,
                template=background_resume_command,
                thread_file=thread_file,
                model=model,
                history=background_resumes,
            )
            if stop is not None:
                last_result["retry_stopped"] = stop
                if stop == STOPPED_REASON:
                    last_result["failure_class"] = "stopped"
                _close_abandoned_retry(root, project_id, task_id, assignee, last_result, event_prefix)
                break
            continue
        transient_retries += 1
        if auto_entry is not None:
            message = (
                f"waiting for {auto_entry['reason']}; resuming the same session at "
                f"{auto_entry['resume_at']} (auto-resume {auto_entry['attempt']}/{auto_resume})"
            )
            _record_change(
                root,
                project_id,
                "attempt.retry-scheduled",
                task_id,
                attempt_id=current_attempt,
                **({"job_id": job_id_of(current_attempt)} if event_prefix == "attempt" else {}),
                wait_seconds=delay,
                mode="auto-resume",
                model=model,
                reason=auto_entry["reason"],
                failure_class=auto_entry["reason"],
                resume_at=auto_entry["resume_at"],
                auto_resume_attempt=auto_entry["attempt"],
                auto_resume_limit=auto_resume,
                message=message,
                **(
                    {"error_excerpt": auto_entry["error_excerpt"]}
                    if auto_entry.get("error_excerpt")
                    else {}
                ),
            )
            _notify_auto_resume(on_auto_resume, auto_resumes, auto_entry)
        else:
            _record_change(
                root,
                project_id,
                "attempt.retry-scheduled",
                task_id,
                attempt_id=current_attempt,
                wait_seconds=delay,
                mode="resume" if resume_command else "restart",
                model=model,
            )
        waited_from = time.monotonic()
        try:
            stopped = _sleep_unless_stopped(delay, stop_file)
        except KeyboardInterrupt:
            last_result["retry_stopped"] = "retry cancelled"
            _close_abandoned_retry(root, project_id, task_id, assignee, last_result, event_prefix)
            break
        if auto_entry is not None:
            auto_entry["waited_seconds"] = round(time.monotonic() - waited_from, 3)
            if stopped:
                auto_entry["stopped"] = True
            last_result["auto_resume"] = [dict(entry) for entry in auto_resumes]
            _notify_auto_resume(on_auto_resume, auto_resumes, None)
        if stopped:
            last_result["retry_stopped"] = STOPPED_REASON
            last_result["failure_class"] = "stopped"
            _close_abandoned_retry(root, project_id, task_id, assignee, last_result, event_prefix)
            break
        if auto_entry is None:
            retry_wait += delay
    return last_result


def _notify_auto_resume(callback, entries, waiting):
    """Mirror auto-resume progress to the caller; a failing mirror never stops the job."""
    if callback is None:
        return
    try:
        callback([dict(entry) for entry in entries], dict(waiting) if waiting else None)
    except Exception:
        pass


def _provider_config_actions(project_id, task_id, model, excerpt):
    """next_actions for a provider that refused the adapter's request shape or model."""
    detail = f" Provider said: {excerpt}" if excerpt else ""
    return [
        {
            "kind": "fix-adapter",
            "command": [
                "continuity",
                "worker",
                "configure",
                "--model",
                model or "<model>",
                "--provider",
                "<provider>",
                "--provider-model",
                "<provider model>",
                "--argv-json",
                "<argv>",
                "--resume-argv-json",
                "<resume argv>",
            ],
            "note": "The provider rejected this adapter's wire API, provider model or a parameter; "
            "a retry repeats the error. Fix the adapter, then resume the card."
            + detail,
        },
        {
            "kind": "handoff",
            "command": [
                "continuity",
                "worker",
                "handoff",
                "--project-id",
                project_id,
                "--task-id",
                task_id,
                "--to-model",
                "<model>",
            ],
            "note": "Or hand the card to another configured model.",
        },
    ]
def _await_background(
    root,
    project_id,
    task_id,
    attempt_id,
    leader_pid,
    evidence,
    *,
    budget,
    job_deadline,
    stop_file,
    template,
    thread_file,
    model,
    history,
):
    """Wait for the worker's background work, then build the same-session resume.

    Returns ``(command, None)`` to resume, or ``(None, reason)`` when the job
    must end instead: a stop request, the job timeout, or no resumable session.
    """
    from . import background_work
    from .retry_policy import resume_argv

    _record_change(
        root,
        project_id,
        "attempt.background-wait",
        task_id,
        attempt_id=attempt_id,
        model=model,
        processes=evidence["processes"],
        pending_steps=evidence["pending_steps"],
        reported_task_ids=evidence["reported_task_ids"],
        max_wait_seconds=round(budget, 3),
    )
    started = time.monotonic()
    try:
        remaining, stopped = background_work.wait_for(
            leader_pid, evidence["processes"], seconds=budget, stop_file=stop_file
        )
    except KeyboardInterrupt:
        return None, "background wait cancelled"
    waited = time.monotonic() - started
    if stopped:
        return None, STOPPED_REASON
    if remaining and time.monotonic() >= job_deadline:
        background_work.stop_leftovers(leader_pid)
        return None, "background work outlived the job timeout"
    text = background_work.describe(evidence, remaining, waited)
    try:
        command = [
            part.replace("{background_work}", text)
            for part in resume_argv(template, thread_file)
        ]
    except (OSError, ValueError, UnicodeError) as exc:
        return None, f"resume unavailable: {exc}"
    history.append(
        {
            "attempt_id": attempt_id,
            "waited_seconds": round(waited, 3),
            "processes": evidence["processes"],
            "still_running": remaining,
            "pending_steps": evidence["pending_steps"],
            "reported_task_ids": evidence["reported_task_ids"],
        }
    )
    _record_change(
        root,
        project_id,
        "attempt.background-resume",
        task_id,
        attempt_id=attempt_id,
        model=model,
        waited_seconds=round(waited, 3),
        still_running=remaining,
        resume=len(history),
    )
    return command, None


def _close_abandoned_retry(root, project_id, task_id, assignee, last_result, event_prefix):
    """A retry announced as `attempt.retrying` never started: end the job now."""
    if event_prefix != "attempt":
        return
    try:
        _record_change(
            root, project_id, "attempt.finished", task_id,
            event_id=f"attempt:{task_id}:{last_result['attempt_id']}:finished",
            attempt_id=last_result["attempt_id"], job_id=job_id_of(last_result["attempt_id"]),
            assignee=assignee, status=last_result["status"],
            return_code=last_result.get("return_code"), reason=last_result.get("retry_stopped"),
            finished_at=_now(), failure_class=last_result.get("failure_class"),
        )
        record_job_outcome(
            root, project_id, task_id, attempt_id=last_result["attempt_id"], assignee=assignee,
            status=last_result["status"], return_code=last_result.get("return_code"),
            reason=last_result.get("retry_stopped"), failure_class=last_result.get("failure_class"),
            **(
                {"error_excerpt": last_result["error_excerpt"]}
                if last_result.get("error_excerpt")
                else {}
            ),
        )
    except (OSError, ValueError):
        pass


def _safe_finish(data_root, **fields):
    try:
        return finish_execution(data_root, **fields)
    except OSError:
        project = fields.pop("project_id")
        task = fields.pop("task_id")
        fields.setdefault("finished_at", _now())
        queued = enqueue(data_root, project, "attempt.finished", task, **fields)
        return {
            "card_projection": "pending-outbox" if queued else "metadata-unavailable",
            "card_status": None,
        }


def daemon_once(
    data_root: Path | str | None, *, project_id: str, ledger: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Reconcile started attempts whose process disappeared without a finish event.

    A caller that already loaded the project's ledger passes it.
    """
    root = Path(data_root or default_data_root())
    ledger = ledger if ledger is not None else _load_ledger(root, project_id)
    bindings = {
        task_id: binding
        for task_id, binding in ledger.get("execution_bindings", {}).items()
        if binding.get("status") == "running"
    }
    # Ordinary dispatches with no in-flight binding must not replay the entire
    # append-only journal. This was the dominant cost on large projects.
    if not bindings:
        return {
            "project_id": project_id,
            "reconciled": [],
            "next_cursor": latest_change_cursor(root, project_id=project_id),
        }
    reconciled = []
    local_host = socket.gethostname()
    now = datetime.now(UTC)
    high_water = latest_change_cursor(root, project_id=project_id)
    # The tails of the in-flight attempts overlap: one pass from the oldest
    # start cursor collects every attempt's events instead of re-reading the
    # same journal rows once per binding.
    since = min(
        binding.get("event_start_cursor")
        if type(binding.get("event_start_cursor")) is int
        else max(0, high_water - 5000)
        for binding in bindings.values()
    )
    events = {task_id: [None, None] for task_id in bindings}
    for row in iter_changes(root, project_id=project_id, since=since):
        row_task = row.get("task_id")
        binding = bindings.get(row_task) if isinstance(row_task, str) else None
        if (
            binding is None
            or row.get("attempt_id") != binding.get("attempt_id")
            or row.get("observed_native")
        ):
            continue
        pair = events[row["task_id"]]
        if row.get("event") in {"attempt.started", "run.started"}:
            pair[0] = row
        elif row.get("event") in {"attempt.finished", "run.finished"}:
            pair[1] = row
    for task_id, binding in bindings.items():
        attempt_id = binding.get("attempt_id")
        started, finished = events[task_id]
        if finished is not None:
            # Finish facts precede the card write, so replay repairs that crash
            # gap with the exact original outcome and report.
            finish_execution(
                root,
                project_id=project_id,
                task_id=task_id,
                assignee=finished.get("assignee"),
                attempt_id=attempt_id,
                status=finished["status"],
                return_code=finished.get("return_code"),
                reason=finished.get("reason"),
                finished_at=finished.get("finished_at"),
                host_id=finished.get("host_id"),
                report=finished.get("report"),
                replay=True,
                event_prefix=finished["event"].split(".")[0],
            )
            reconciled.append(attempt_id)
            continue
        evidence = {**binding, **(started or {})}
        host_id = evidence.get("host_id")
        pid = evidence.get("pid")
        if host_id and host_id != local_host:
            continue
        alive = _alive(pid) if type(pid) is int else False
        current_identity = _process_identity(pid) if alive else None
        reused = bool(
            alive
            and evidence.get("process_identity")
            and current_identity
            and evidence["process_identity"] != current_identity
        )
        if alive and not reused:
            continue
        if started is None and type(pid) is not int:
            bound_at = evidence.get("bound_at")
            try:
                age = (
                    now - datetime.fromisoformat(str(bound_at).replace("Z", "+00:00"))
                ).total_seconds()
            except (TypeError, ValueError):
                age = 0
            # A concurrent launcher may be between bind and start-event write.
            if age < 15:
                continue
            # Missing process evidence cannot prove death. Host restart
            # reconciliation uses boot-bound reservations separately.
            continue
        finish_execution(
            root,
            project_id=project_id,
            task_id=task_id,
            attempt_id=attempt_id,
            assignee=binding.get("assignee"),
            pid=pid,
            host_id=host_id or local_host,
            status="interrupted",
            return_code=None,
            reason="process-identity-changed" if reused else "process-not-alive",
            event_prefix=(started or {}).get("event", "attempt.started").split(".")[0],
        )
        reconciled.append(attempt_id)
    return {
        "project_id": project_id,
        "reconciled": reconciled,
        "next_cursor": latest_change_cursor(root, project_id=project_id),
    }
