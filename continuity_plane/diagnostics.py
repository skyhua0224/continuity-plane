"""Compiler-style diagnostics and policy-registered repository checks."""

from __future__ import annotations

import os
import re
import shlex
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from . import verification_gate

MAX_OUTPUT_TAIL = 2048
MAX_SUMMARY_BYTES = 4096
_LINE = re.compile(
    r"^(?:(?P<path>[^:\n]+):(?P<line>\d+):\s*)?"
    r"(?P<severity>error|warning)"
    r"(?:\s+\[(?P<check_id>[^\]]+)\])?\s*:?[ \t]+"
    r"(?P<message>.*?)(?:;\s*fix:\s*(?P<fix>.*?))?"
    r"(?:;\s*why:\s*(?P<why>.*))?$"
)
_GIT_ENV_KEYS = frozenset(
    {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR"}
)


def diagnostic(
    *,
    message: str,
    severity: str = "error",
    check_id: str | None = None,
    path: str | None = None,
    line: int | str | None = None,
    fix: str | None = None,
    why: str | None = None,
    output_tail: str | None = None,
) -> dict[str, Any]:
    """Build a JSON-friendly diagnostic with absent values omitted."""
    result: dict[str, Any] = {
        "severity": severity,
        "message": str(message).strip(),
    }
    if check_id:
        result["check_id"] = check_id
    if path:
        result["path"] = str(path)
    if line not in (None, ""):
        try:
            result["line"] = int(line)
        except (TypeError, ValueError):
            pass
    if fix:
        result["fix"] = str(fix).strip()
    if why:
        result["why"] = str(why).strip()
    if output_tail:
        result["output_tail"] = output_tail[-MAX_OUTPUT_TAIL:]
    return result


def format_diagnostic(value: dict[str, Any]) -> str:
    """Render one diagnostic in the stable one-line format."""
    prefix = ""
    if value.get("path"):
        prefix += str(value["path"])
        if value.get("line") is not None:
            prefix += f":{value['line']}"
        prefix += ": "
    else:
        prefix = ""
    text = f"{prefix}{value.get('severity', 'error')}"
    if value.get("check_id"):
        text += f" [{value['check_id']}]"
    text += f" {value.get('message', '')}".rstrip()
    if value.get("fix"):
        text += f"; fix: {value['fix']}"
    if value.get("why"):
        text += f"; why: {value['why']}"
    return text


def parse_diagnostic(line: str, *, default_check_id: str | None = None) -> dict[str, Any] | None:
    """Parse one compiler-style line, returning ``None`` for unrelated output."""
    match = _LINE.match(str(line).strip())
    if not match:
        return None
    values = match.groupdict()
    return diagnostic(
        path=values["path"],
        line=values["line"],
        severity=values["severity"],
        check_id=values["check_id"] or default_check_id,
        message=values["message"],
        fix=values["fix"],
        why=values["why"],
    )


def parse_line(line: str, *, default_check_id: str | None = None) -> dict[str, Any] | None:
    return parse_diagnostic(line, default_check_id=default_check_id)


def render_summary(values: list[dict[str, Any]] | tuple[dict[str, Any], ...], limit: int = MAX_SUMMARY_BYTES) -> str:
    """Render a bounded summary with errors first and a count when truncated."""
    rows = sorted(values, key=lambda value: 0 if value.get("severity") == "error" else 1)
    if not rows:
        return ""
    limit = max(1, min(int(limit), MAX_SUMMARY_BYTES))
    output: list[str] = []
    omitted = 0
    used = 0
    for value in rows:
        line = format_diagnostic(value)
        size = len(line.encode()) + (1 if output else 0)
        if used + size > limit:
            omitted += 1
            continue
        output.append(line)
        used += size
    if omitted:
        suffix = f"({omitted} more diagnostics)"
        while output and len(("\n".join(output) + "\n" + suffix).encode()) > limit:
            omitted += 1
            output.pop()
        output.append(suffix)
    return "\n".join(output)


def summary(values: list[dict[str, Any]] | tuple[dict[str, Any], ...], limit: int = MAX_SUMMARY_BYTES) -> str:
    return render_summary(values, limit)


def counts(values: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> dict[str, int]:
    return {
        "errors": sum(value.get("severity") == "error" for value in values),
        "warnings": sum(value.get("severity") == "warning" for value in values),
        "total": len(values),
    }


def without_installed_package(env: dict[str, str]) -> dict[str, str]:
    """`env` without an installed Continuity's site-packages on PYTHONPATH.

    A job's supervisor is launched with this package's own location there
    (worker_dispatch._runner_env). When that is an installed copy, a command
    that checks a checkout finds it as installed distributions too: pip then
    skips a wheel the command meant to install. A source directory stays.
    """
    own = Path(__file__).resolve().parent.parent
    if own.name not in {"site-packages", "dist-packages"}:
        return env
    kept = [
        entry for entry in env.get("PYTHONPATH", "").split(os.pathsep)
        if entry and entry != str(own)
    ]
    env = {key: value for key, value in env.items() if key != "PYTHONPATH"}
    if kept:
        env["PYTHONPATH"] = os.pathsep.join(kept)
    return env


def _env() -> dict[str, str]:
    return without_installed_package({
        key: value
        for key, value in os.environ.items()
        if not key.startswith("CONTINUITY_")
        and not re.search(r"TOKEN|SECRET|PASSWORD|PASSWD|API_?KEY|PRIVATE_?KEY|CREDENTIAL", key, re.I)
        and key not in _GIT_ENV_KEYS
    })


def _kill_group(process: subprocess.Popen) -> None:
    try:
        if hasattr(os, "killpg"):
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except OSError:
        pass


def _git(checkout: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            env=_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def changed_files(checkout: str | Path, integration_root: str | Path | None = None, ref: str = "refs/heads/main") -> list[str]:
    """Return tracked files changed from the integration merge-base."""
    root = Path(checkout)
    base = _git(root, "merge-base", "HEAD", ref)
    if not base and integration_root:
        authority = Path(integration_root)
        base = _git(authority, "merge-base", "HEAD", ref)
    if not base:
        return []
    text = _git(root, "diff", "--name-only", f"{base.strip()}...HEAD") or ""
    working = _git(root, "diff", "--name-only", "HEAD") or ""
    untracked = _git(root, "ls-files", "--others", "--exclude-standard") or ""
    values = {
        line.strip().replace("\\", "/")
        for content in (text, working, untracked)
        for line in content.splitlines()
        if line.strip()
    }
    return sorted(values)


def select_checks(checks: list[dict[str, Any]], files: list[str] | tuple[str, ...], *, all_checks: bool = False) -> list[dict[str, Any]]:
    """Select registered checks whose path globs cover a changed file."""
    if all_checks:
        return list(checks)
    selected = []
    for check in checks:
        paths = check.get("paths") or []
        if not paths or any(verification_gate.matches(path, paths) for path in files):
            selected.append(check)
    return selected


CUT_SHORT = "not run: stopped by the controller"


def _run_process(spec: dict[str, Any], checkout: Path, *, env=None, stopped=None) -> tuple[int | None, str, float, str | None]:
    try:
        argv = shlex.split(spec["command"])
    except (KeyError, ValueError) as exc:
        return None, "", 0.0, f"not run: {exc}"
    if not argv:
        return None, "", 0.0, "not run: the command is empty"
    started = time.monotonic()
    try:
        process = subprocess.Popen(
            argv,
            cwd=str(checkout),
            env=_env() if env is None else env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
        )
    except OSError as exc:
        return None, "", time.monotonic() - started, f"not run: {exc}"
    deadline = started + int(spec.get("timeout_seconds") or 900)
    while time.monotonic() < deadline and not (stopped and stopped()):
        try:
            remaining = deadline - time.monotonic()
            output, _ = process.communicate(timeout=min(1, remaining) if stopped else remaining)
            break
        except subprocess.TimeoutExpired:
            continue
    else:
        cut = time.monotonic() < deadline  # left for a stop request, not the limit
        _kill_group(process)
        try:
            output, _ = process.communicate(timeout=10)
        except (OSError, subprocess.SubprocessError):
            output = b""
            process.wait()
        elapsed = time.monotonic() - started
        return process.returncode, output[-MAX_OUTPUT_TAIL:].decode("utf-8", "replace"), elapsed, (
            CUT_SHORT if cut else f"timeout after {elapsed:.2f}s (limit {spec.get('timeout_seconds')}s)"
        )
    elapsed = time.monotonic() - started
    return process.returncode, output[-MAX_OUTPUT_TAIL:].decode("utf-8", "replace"), elapsed, None


def run_check(spec: dict[str, Any], checkout: str | Path, *, stopped=None) -> dict[str, Any]:
    """Run one registered check and turn its output into diagnostics."""
    root = Path(checkout)
    returncode, output, elapsed, problem = _run_process(spec, root, stopped=stopped)
    check_id = spec["id"]
    values: list[dict[str, Any]] = []
    if problem == CUT_SHORT:
        return {"id": check_id, "command": spec["command"], "status": "not-run",
                "seconds": round(elapsed, 3), "diagnostics": [], "output_tail": output}
    if problem:
        values.append(
            diagnostic(
                message=f"{check_id}: {problem}",
                severity=spec.get("severity", "error"),
                check_id=check_id,
                fix=spec.get("fix"),
                why=spec.get("why"),
                output_tail=output,
            )
        )
    elif spec.get("format", "diagnostics") == "diagnostics":
        values = [
            parsed
            for line in output.splitlines()
            if (parsed := parse_diagnostic(line, default_check_id=check_id)) is not None
        ]
        for value in values:
            if spec.get("fix"):
                value.setdefault("fix", spec["fix"])
            if spec.get("why"):
                value.setdefault("why", spec["why"])
    elif spec.get("format") == "regex":
        matcher = re.compile(spec["pattern"])
        for line in output.splitlines():
            match = matcher.search(line)
            if match:
                values.append(
                    diagnostic(
                        path=match.group("path"),
                        line=match.group("line"),
                        message=match.group("message"),
                        severity=spec.get("severity", "error"),
                        check_id=check_id,
                        fix=spec.get("fix"),
                        why=spec.get("why"),
                    )
                )
    if not problem and not values and returncode not in (0, None):
        # A failing command whose output matched nothing still fails.
        values.append(
            diagnostic(
                message=f"{check_id}: failed" + (f" ({output.strip()})" if output.strip() else ""),
                severity=spec.get("severity", "error"),
                check_id=check_id,
                fix=spec.get("fix"),
                why=spec.get("why"),
                output_tail=output,
            )
        )
    status = "fail" if values and any(value["severity"] == "error" for value in values) else "pass"
    if problem and not values:
        status = "fail"
    return {
        "id": check_id,
        "command": spec["command"],
        "status": status,
        "seconds": round(elapsed, 3),
        "diagnostics": values,
        "output_tail": output,
    }


def run_checks(
    checks: list[dict[str, Any]],
    checkout: str | Path,
    *,
    changed: list[str] | tuple[str, ...] | None = None,
    all_checks: bool = False,
    guard=lambda: None,
    stopped=None,
    on_result=lambda row: None,
) -> dict[str, Any]:
    selected = select_checks(checks, changed or [], all_checks=all_checks)
    def checked(spec):
        guard()
        result = run_check(spec, checkout, stopped=stopped)
        on_result(result)
        guard()
        return result

    with ThreadPoolExecutor(max_workers=max(1, min(8, len(selected)))) as pool:
        rows = list(pool.map(checked, selected))
    values = [value for row in rows for value in row["diagnostics"]]
    return {
        "checks": rows,
        "diagnostics": values,
        "counts": counts(values),
        "summary": render_summary(values),
        "changed_files": list(changed or []),
    }


def policy_checks(data_root, project_id: str | None, checkout: str | Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load registered checks from the integration policy or this checkout."""
    if project_id:
        policy = verification_gate.load_policy(data_root, project_id)
        if policy.get("errors"):
            source = policy.get("source") or {}
            if not source.get("commit"):
                return [], source
            raise ValueError("; ".join(policy["errors"]))
        return policy.get("check", []), policy.get("source", {})
    path = Path(checkout) / verification_gate.POLICY_FILE
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    policy, errors = verification_gate.parse_policy(text)
    if errors:
        raise ValueError("; ".join(errors))
    return policy["check"], {"root": str(checkout), "ref": "HEAD", "commit": None}


def run_registered_checks(
    data_root,
    project_id: str | None,
    checkout: str | Path,
    *,
    all_checks: bool = False,
    changed: list[str] | None = None,
) -> dict[str, Any]:
    checks, source = policy_checks(data_root, project_id, checkout)
    if changed is None:
        changed = changed_files(checkout, source.get("root"), source.get("ref", "refs/heads/main"))
    result = run_checks(checks, checkout, changed=changed, all_checks=all_checks)
    result["source"] = source
    return result


def append_report_section(text: str, result: dict[str, Any]) -> str:
    if not result.get("diagnostics"):
        return text
    section = "## Diagnostics\n\n" + render_summary(result["diagnostics"]) + "\n"
    return text.rstrip() + "\n\n" + section


def record_event(
    data_root,
    project_id: str,
    task_id: str,
    result: dict[str, Any],
    *,
    model: str | None = None,
    assignee: str | None = None,
    job_id: str | None = None,
    mode: str | None = None,
    outcome: str | None = None,
) -> None:
    from .execution_outbox import change

    by_check = {
        row["id"]: counts(row.get("diagnostics", []))
        for row in result.get("checks", [])
    }
    change(
        data_root,
        project_id,
        "task.diagnostics",
        task_id,
        job_id=job_id,
        model=model,
        assignee=assignee,
        mode=mode,
        outcome=outcome,
        counts=result.get("counts", {}),
        by_check=by_check,
        diagnostics=result.get("diagnostics", []),
    )


def aggregate_stats(events: list[dict[str, Any]]) -> dict[str, Any]:
    by_check: dict[str, int] = {}
    by_assignee: dict[str, int] = {}
    by_model: dict[str, int] = {}
    for event in events:
        for check_id, value in (event.get("by_check") or {}).items():
            by_check[check_id] = by_check.get(check_id, 0) + int((value or {}).get("total", 0))
        count = int((event.get("counts") or {}).get("total", 0))
        if event.get("assignee"):
            by_assignee[event["assignee"]] = by_assignee.get(event["assignee"], 0) + count
        if event.get("model"):
            by_model[event["model"]] = by_model.get(event["model"], 0) + count
    ordered = lambda value: dict(sorted(value.items(), key=lambda item: (-item[1], item[0])))
    return {
        "events": len(events),
        "violations": ordered(by_check),
        "by_check": ordered(by_check),
        "by_assignee": ordered(by_assignee),
        "by_model": ordered(by_model),
    }
