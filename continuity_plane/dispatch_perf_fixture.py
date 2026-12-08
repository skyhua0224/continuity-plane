"""A generated data root with the shapes of a long-lived Continuity installation.

The counts and sizes follow a real installation: thousands of cards (live and
archived) in one ledger, an append-only change journal grown by heartbeats,
many worker-job directories, several registered projects with live
reservations, and a Git repository with a linked worktree. The content is
generated; nothing is copied from an installation.

``tools/profile_dispatch_path.py`` profiles a dispatch on it and
``tests/test_dispatch_perf.py`` bounds the work a dispatch preview does on it.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .collaboration_registry import (
    GUARDED_DISPATCH_LEDGER_SCHEMA,
    TASK_CARD_SCHEMA,
    VERSION,
    _atomic_write,
    _ledger_path,
    register_project,
)

PROJECT_ID = "scale"
TASK_ID = "perf-target"
MODEL = "recorder"
CONTROLLER = "fixture-controller"
TOKEN = "fixture-token-0123456789abcdef"
# Live attempts are recorded on another host: a local dispatcher neither can
# nor should inspect their processes, so the fixture stays intact between runs.
REMOTE_HOST = "peer-host"

_STATUSES = (
    ("queued", 0.45),
    ("superseded", 0.2),
    ("merged", 0.13),
    ("blocked", 0.08),
    ("ready-for-review", 0.08),
    ("completed", 0.03),
    ("dispatched", 0.02),
    ("active", 0.01),
)
_LANES = ("backend", "frontend", "data", "release", "docs")
_VERBS = ("Parse", "Validate", "Index", "Refresh", "Render", "Bound", "Cache", "Replay")
_NOUNS = ("ledger", "journal", "reservation", "worktree", "packet", "receipt", "cursor", "prompt")
_EVENTS = (
    ("attempt.heartbeat", 0.9),
    ("task.updated", 0.035),
    ("task.added", 0.015),
    ("attempt.started", 0.012),
    ("attempt.finished", 0.012),
    ("run.started", 0.006),
    ("run.finished", 0.006),
    ("task.run-projected", 0.006),
    ("message.sent", 0.004),
    ("rule.updated", 0.002),
    ("lesson.recorded", 0.002),
)
_HEARTBEAT_TAIL = 400


def _git(root, *args):
    subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    )


def _stamp(moment):
    return moment.isoformat()


def _job_id(rng):
    return "job-" + rng.getrandbits(64).to_bytes(8, "big").hex()


def _status_for(index):
    position = (index * 0.618033988749895) % 1.0
    low = 0.0
    for status, share in _STATUSES:
        low += share
        if position < low:
            return status
    return "queued"


def _card(task_id, status, *, assignee, worktree, branch, created, updated, lane, title, objective, next_action, exit_criteria, mode="patch", commit=None):
    return {
        "schema_version": TASK_CARD_SCHEMA,
        "task_id": task_id,
        "lane_id": lane,
        "mode": mode,
        "priority": "p1",
        "status": status,
        "title": title,
        "objective": objective,
        "next_action": next_action,
        "assignee": assignee,
        "worktree": worktree,
        "report_policy": "silent_until_stage_complete",
        "allowed_files": [],
        "preauthorized_effects": [],
        "queued_effects": [],
        "dependencies": [],
        "exit_criteria": exit_criteria,
        "blocked_reason": None,
        "result": None,
        "branch": branch,
        "commit": commit,
        "verification": None,
        "landed_commit": None,
        "released_in": None,
        "created_at": created,
        "updated_at": updated,
    }


def _body(rng, index, *, size=1800):
    """A card body with the identifier density of a real one."""
    verbs = rng.sample(_VERBS, 3)
    nouns = rng.sample(_NOUNS, 3)
    parts = [
        f"# Problem {index}\n",
        # Two identifiers that exist in the generated repository, so the
        # prompt's code context resolves definitions and usage lines.
        f"`generated_function_{index % 16}_{index % 12}` rebuilds the {nouns[0]} on every call, "
        f"and `generated_function_{(index + 5) % 16}_{(index + 7) % 12}` repeats work that the "
        "previous call already did.\n",
        "The " + nouns[0] + " is rebuilt on every call, and " + verbs[0].lower()
        + " repeats work that the previous call already did. "
        "Profile the hot path with cProfile and count subprocess calls.\n",
        "# Want\n",
        f"1. Fix the dominant cost in `_dispatch_{nouns[1]}` and `load{verbs[1]}Rows`.\n"
        f"2. Keep behaviour identical; existing tests must pass.\n"
        f"3. Report a table: operation, before seconds and subprocess count, after.\n",
        "# Conventions\n",
        "- Run tests with `python3 -m unittest tests.test_<module>`; lint `ruff check .`.\n"
        "- Do not run benchmarks at high parallelism; the host is shared.\n"
        "- Text file I/O must pass `encoding=\"utf-8\"`.\n",
    ]
    filler = (
        "The dispatch path must not scan every project's job directories or "
        "re-serialise the whole ledger; a worker_job_index and a changes_journal "
        "are read once per call. "
    )
    while sum(len(part) for part in parts) < size:
        parts.append(filler)
    return "\n".join(parts)[:size]


def _code_file(index):
    """A module with the symbol and term density of a real source file."""
    words = " ".join(
        f"generated_term_{index}_{number}" for number in range(96)
    )
    lines = [
        f'"""Generated module {index}.\n\n{words}\n"""\n',
        "import json\n",
        "\n\n",
        f"_TERMS_{index} = [{words}]\n\n",
    ]
    for number in range(12):
        lines.append(
            f"def generated_function_{index}_{number}(value, *, cache=None):\n"
            f"    \"\"\"Return a bounded row for value {number}.\"\"\"\n"
            "    rows = []\n"
            "    for item in value or []:\n"
            f"        rows.append({{\"key\": item, \"index\": len(rows), \"tag\": generated_term_{index}_{number % 96}}})\n"
            "    return rows[:64]\n\n"
        )
    return "".join(lines)


def _write_repository(repo, worktree, *, code_files):
    """A checkout on `main` with `code_files` modules and a linked worktree."""
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "fixture@example.test")
    _git(repo, "config", "user.name", "fixture")
    (repo / "continuity-checks.toml").write_text(
        "[[check]]\nid = \"unit\"\ncommand = \"python3 -m unittest\"\nrequired = true\n",
        encoding="utf-8",
    )
    for index in range(code_files):
        directory = repo / "package" / f"group_{index % 20}"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"module_{index}.py").write_text(_code_file(index), encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "fixture")
    worktree.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-q", "-b", "perf/target", str(worktree))
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _adapters(data, *, names):
    """Custom-provider adapters bound to this host and profile."""
    from .runtime_origin import current

    origin = current("custom")
    executable = sys.executable
    profiles = {}
    for name in names:
        profiles[name] = {
            "model": name,
            "provider": "custom",
            "provider_model": name,
            "executable": executable,
            "argv": [executable, "-c", "import sys; sys.exit(0)", "{prompt}"],
            "resume_argv": [
                executable,
                "-c",
                "import sys; sys.exit(0)",
                "{thread_id}",
                "{prompt}",
            ],
            "profile_provider": "custom",
            "official_subscription": False,
            "execution_origin": origin,
        }
    (Path(data) / "executor-adapters.json").write_text(
        json.dumps(profiles, indent=2) + "\n", encoding="utf-8"
    )
    return profiles


def _rules(*, count, now):
    rows = []
    for index in range(count):
        rows.append(
            {
                "rule_id": f"rule-{index:02d}",
                "text": f"Rule {index}: keep the dispatch path bounded and identical in behaviour; report before and after counts.",
                "audience": ["all", "worker", "controller", "lane:backend"][index % 4],
                "status": "active",
                "attachment": None,
                "retired_reason": None,
                "revision": 1,
                "updated_at": _stamp(now),
            }
        )
    return rows


def _journal(path, *, lines, task_ids, now, seed):
    """An append-only journal of heartbeat-dominated events ending near `now`."""
    start = now - timedelta(days=30)
    events = []
    for name, share in _EVENTS:
        events.extend([name] * max(1, round(share * 1000)))
    span = max(1, lines)
    with path.open("w", encoding="utf-8") as stream:
        for cursor in range(1, lines + 1):
            moment = start + (now - start) * (cursor / span)
            event = events[cursor % len(events)]
            task_id = task_ids[(cursor * 7919 + seed) % len(task_ids)]
            row = {
                "cursor": cursor,
                "observed_at": _stamp(moment),
                "event": event,
                "task_id": task_id,
                "assignee": "worker-" + MODEL,
                "attempt_id": f"job-{cursor % 97:016x}",
                "elapsed_seconds": cursor % 3600,
                "host_id": REMOTE_HOST,
                "pid": 2000000000 + cursor % 97,
                "process_identity": "2026-01-01T00:00:00+00:00",
            }
            stream.write(json.dumps(row, sort_keys=True) + "\n")


def _plan(jobdir, job_id, *, task_id, status, now, profile, worktree, prompt):
    """A job document of the shape `dispatch` writes."""
    return {
        "status": status,
        "job_status": status,
        "dispatched_at": _stamp(now - timedelta(hours=2)),
        "started_at": _stamp(now - timedelta(hours=2)) if status != "dispatched" else None,
        "task_id": task_id,
        "model": MODEL,
        "channel": "other",
        "assignee": "worker-" + MODEL,
        "effort": "high",
        "timeout_seconds": 86400.0,
        "idle_timeout_seconds": 5400.0,
        "command": [profile["executable"], "-c", "pass", prompt],
        "prompt_sha256": hashlib.sha256(job_id.encode()).hexdigest(),
        "task_context_sha256": hashlib.sha256(task_id.encode()).hexdigest(),
        "scope_sha256": hashlib.sha256((task_id + job_id).encode()).hexdigest(),
        "command_receipt": [profile["executable"], "-c", "pass", "<prompt>"],
        "rules_digest": hashlib.sha256(b"rules").hexdigest(),
        "rules_audience": "worker",
        "controller": CONTROLLER,
        "job_id": job_id,
        "worktree": worktree,
        "job_dir": str(jobdir),
        "thread_file": str(jobdir / "thread"),
        "report_file": str(jobdir / "report.md"),
        "resume": False,
        "retry": 0,
        "fallback_models": [],
        "control_root": "",
        "execution_origin": profile["execution_origin"],
    }


def _job_directory(directory, job_id, *, task_id, status, now, profile, worktree, prompt):
    jobdir = directory / "worker-jobs" / job_id
    jobdir.mkdir(parents=True)
    plan = _plan(
        jobdir,
        job_id,
        task_id=task_id,
        status=status,
        now=now,
        profile=profile,
        worktree=worktree,
        prompt=prompt,
    )
    if status == "running":
        plan.update(
            runner_pid=2000000000,
            runner_identity=None,
            runner_host=REMOTE_HOST,
            reason="running",
        )
    (jobdir / "job.json").write_text(
        json.dumps({**plan, "project_id": ""}, indent=2) + "\n", encoding="utf-8"
    )
    (jobdir / "prompt.txt").write_text(
        "Continue the assigned task.\n", encoding="utf-8"
    )
    (jobdir / "thread").write_text(
        "thread-" + job_id[4:16] + "\n", encoding="utf-8"
    )
    if status not in {"dispatched", "running"}:
        (jobdir / "result.json").write_text(
            json.dumps(
                {
                    "attempt_id": job_id,
                    "status": status,
                    "return_code": 0 if status == "completed" else None,
                    "reason": "finished" if status == "completed" else "stopped",
                    "failure_class": None,
                    "job_id": job_id,
                    "finished_at": _stamp(now - timedelta(hours=1)),
                    "executed": True,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        (jobdir / "report.md").write_text(
            "## Summary\nDone; 3 checks passed.\n", encoding="utf-8"
        )
    return plan


def _history_row(plan, *, status, now):
    ended = status not in {"dispatched", "running"}
    return {
        "job_id": plan["job_id"],
        "task_id": plan["task_id"],
        "model": MODEL,
        "assignee": plan["assignee"],
        "status": status,
        "job_status": status,
        "dispatched_at": plan["dispatched_at"],
        "started_at": plan.get("started_at"),
        "finished_at": _stamp(now - timedelta(hours=1)) if ended else None,
        "exit_code": 0 if status == "completed" else None,
        "updated_at": _stamp(now - timedelta(hours=1)),
    }


def _project(
    data,
    project_id,
    repo,
    *,
    now,
    cards,
    archived,
    journal_lines,
    job_dirs,
    live_bindings,
    index_prompt_bytes,
    profiles,
    seed,
    commit,
    worktree,
    target,
):
    """Write one project's documents."""
    rng = random.Random(seed + len(project_id))
    directory = data / "projects" / project_id
    directory.mkdir(parents=True)
    register_project(data, project_id=project_id, control_root=repo)
    created = now - timedelta(days=20)
    task_ids = [f"{project_id}-{index:05d}" for index in range(cards)]
    tasks = []
    details = {}
    bindings = {}
    for index, task_id in enumerate(task_ids):
        status = _status_for(index)
        assignee = None if status == "queued" and index % 3 else "worker-" + MODEL
        card = _card(
            task_id,
            status,
            assignee=assignee,
            worktree=str(repo) if index % 7 == 0 else None,
            branch=f"w/{task_id}" if index % 5 == 0 else None,
            created=_stamp(created + timedelta(minutes=index)),
            updated=_stamp(created + timedelta(minutes=index, hours=3)),
            lane=_LANES[index % len(_LANES)],
            title=f"{rng.choice(_VERBS)} the {rng.choice(_NOUNS)} {index}",
            objective=f"Make {rng.choice(_NOUNS)} handling bounded for card {index}.",
            next_action=f"Run the {rng.choice(_NOUNS)} tests and report.",
            exit_criteria=["PASS"],
            commit=commit if status in {"merged", "completed"} else None,
        )
        tasks.append(card)
        body = _body(rng, index, size=900 + (index % 7) * 250)
        detail = {
            "body": body,
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "body_revision": 1,
            "body_updated_at": card["updated_at"],
            "created_by": CONTROLLER,
        }
        if index % 4 == 0:
            detail["milestone_id"] = f"m-{index % 5}"
        if status in {"completed", "merged"}:
            report = f"## Summary\nImplemented {card['title']} at {commit}.\n"
            detail["report"] = {
                "text": report,
                "sha256": hashlib.sha256(report.encode()).hexdigest(),
            }
            detail["verification_records"] = [{"id": 1, "status": "pass"}]
        details[task_id] = detail
        if index % 3 == 0 and status != "queued":
            bindings[task_id] = {
                "attempt_id": _job_id(rng),
                "assignee": assignee,
                "bound_at": card["updated_at"],
                "started_at": card["updated_at"],
                "status": "finished",
                "model": MODEL,
                "host_id": REMOTE_HOST,
                "pid": 2000000000 + index,
                "process_identity": None,
                "event_start_cursor": journal_lines // 2,
                "used_attempt_ids": [],
            }
    archived_tasks = {
        f"{project_id}-old-{index:05d}": {
            "status": "superseded" if index % 2 else "merged",
            "archived_at": _stamp(created - timedelta(days=index % 30)),
            "file": f"archive/{index % 10:02d}.jsonl",
            "title": f"Archived card {index}",
        }
        for index in range(archived)
    }
    if target:
        # The card a dispatch targets: queued, unassigned, in the linked worktree.
        card = _card(
            TASK_ID,
            "queued",
            assignee=None,
            worktree=str(worktree),
            branch="perf/target",
            created=_stamp(created),
            updated=_stamp(now - timedelta(minutes=5)),
            lane="backend",
            title="Bound the dispatch hot path",
            objective="Profile and fix the dominant costs of a worker dispatch.",
            next_action="Build a fixture, profile, fix, and report before/after.",
            exit_criteria=[
                "Profile names the top costs",
                "Regression test bounds the work",
                "ruff check . passes",
            ],
        )
        tasks.append(card)
        body = _body(rng, cards, size=2600)
        details[TASK_ID] = {
            "body": body,
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "body_revision": 2,
            "body_updated_at": card["updated_at"],
            "created_by": CONTROLLER,
        }
        task_ids.append(TASK_ID)
    profile = profiles[MODEL]
    context = {
        "schema_version": "context.project-context/v1",
        "sessions": {},
        "lessons": {
            f"lesson-{index}": {
                "lesson_id": f"lesson-{index}",
                "text": f"Lesson {index}: verify the {rng.choice(_NOUNS)} before changing it.",
                "source": "report",
                "tags": ["dispatch"],
                "task_id": None,
                "authority": "reported-experience-not-policy-or-verified-evidence",
                "recorded_at": _stamp(created),
            }
            for index in range(40)
        },
        "handoff": {},
        "controller_required": True,
        "integration": {"root": str(repo), "ref": "refs/heads/main"},
        "dispatch_reservations": {},
        "native_attempts": {
            f"native-{index:04d}": {
                "attempt_id": f"native-{index:04d}",
                "status": "finished",
                "agent_type": "worker",
                "session": f"session-{index:04d}",
                "generation": 1,
                "observed_at": _stamp(created + timedelta(hours=index)),
            }
            for index in range(170)
        },
        "native_pending_events": {},
    }
    # Live attempts: running bindings whose attempt started far back in the
    # journal, as on a project with long-running workers, with fresh
    # heartbeats appended at the end of the journal.
    live = []
    for index in range(live_bindings):
        card = tasks[index * 11]
        task_id = card["task_id"]
        job_id = _job_id(rng)
        card.update(status="dispatched", assignee="worker-" + MODEL)
        bindings[task_id] = {
            "attempt_id": job_id,
            "assignee": "worker-" + MODEL,
            "bound_at": _stamp(now - timedelta(hours=1 + index)),
            "started_at": _stamp(now - timedelta(hours=1 + index)),
            "status": "running",
            "model": MODEL,
            "host_id": REMOTE_HOST,
            "pid": 2000000000 + 5000 + index,
            "process_identity": None,
            "event_start_cursor": max(1, journal_lines - 500 - index * 2200),
            "used_attempt_ids": [],
        }
        context["dispatch_reservations"][task_id] = {
            "job_id": job_id,
            "client": "custom",
            "channel": "other",
            "model": MODEL,
            "origin": profile["execution_origin"],
            "owner": CONTROLLER,
            "fence": 1,
            "reserved_at": (now - timedelta(hours=1 + index)).timestamp(),
            "host_sha256": profile["execution_origin"]["host_sha256"],
            "boot_sha256": None,
        }
        live.append((task_id, job_id))
    prompt = ("Continue the assigned task; preserve completed progress.\n" * 64)[
        :index_prompt_bytes
    ]
    ledger = {
        "schema_version": GUARDED_DISPATCH_LEDGER_SCHEMA,
        "writer_version": VERSION,
        "tasks": tasks,
        "effect_requests": [],
        "updated_at": _stamp(now),
        "execution_bindings": bindings,
        "workflow_records": {"decision": {}, "batch": {}},
        "task_details": details,
        "archived_tasks": archived_tasks,
        "minimum_reader_schema": 4,
        "controller_fencing_required": True,
    }
    _atomic_write(_ledger_path(data, project_id), ledger)
    changes = directory / "changes.jsonl"
    _journal(changes, lines=journal_lines, task_ids=task_ids, now=now, seed=seed)
    with changes.open("a", encoding="utf-8") as stream:
        for index in range(_HEARTBEAT_TAIL if live else 0):
            task_id, job_id = live[index % len(live)]
            stream.write(
                json.dumps(
                    {
                        "assignee": "worker-" + MODEL,
                        "attempt_id": job_id,
                        "cursor": journal_lines + index + 1,
                        "elapsed_seconds": index * 10,
                        "event": "attempt.heartbeat",
                        "observed_at": _stamp(now - timedelta(seconds=_HEARTBEAT_TAIL - index)),
                        "pid": 2000000000 + 5000,
                        "task_id": task_id,
                    },
                    sort_keys=True,
                )
                + "\n"
            )
    # Job directories, the per-task index and the bounded history.
    index_rows = {}
    history = {}
    for task_id, job_id in live:
        plan = _job_directory(
            directory,
            job_id,
            task_id=task_id,
            status="running",
            now=now,
            profile=profile,
            worktree="",
            prompt=prompt,
        )
        index_rows[task_id] = plan
        history[job_id] = _history_row(plan, status="running", now=now)
    for number in range(job_dirs):
        task_id = task_ids[(number * 13) % cards]
        status = ("completed", "failed", "interrupted", "dispatched")[number % 4]
        plan = _job_directory(
            directory,
            _job_id(rng),
            task_id=task_id,
            status=status,
            now=now,
            profile=profile,
            worktree="",
            prompt=prompt,
        )
        index_rows[task_id] = plan
        history[plan["job_id"]] = _history_row(plan, status=status, now=now)
    for number in range(job_dirs * 4):
        job_id = _job_id(rng)
        history[job_id] = {
            "job_id": job_id,
            "task_id": task_ids[number % cards],
            "model": MODEL,
            "assignee": "worker-" + MODEL,
            "status": "completed",
            "job_status": "completed",
            "dispatched_at": _stamp(now - timedelta(days=2)),
            "started_at": _stamp(now - timedelta(days=2)),
            "finished_at": _stamp(now - timedelta(days=2) + timedelta(hours=1)),
            "exit_code": 0,
            "updated_at": _stamp(now - timedelta(days=1)),
        }
    _atomic_write(directory / "worker-jobs.json", index_rows)
    _atomic_write(directory / "worker-job-history.json", history)
    _atomic_write(directory / "project-context.json", context)
    _atomic_write(directory / "rules.json", _rules(count=12, now=now))


def build(
    destination,
    *,
    cards=3000,
    archived=2000,
    journal_lines=300_000,
    job_dirs=300,
    index_prompt_bytes=6000,
    peers=4,
    code_files=600,
    live_bindings=6,
    seed=20261208,
    now=None,
    lease_seconds=86400,
):
    """Write a complete installation under `destination`; returns its handles.

    `destination` must not exist. The returned dict names the data root, the
    registered checkout, the card's linked worktree, the controller lease and
    an environment that keeps every derived cache inside the fixture.
    """
    destination = Path(destination)
    if destination.exists():
        raise ValueError("fixture destination must not exist")
    now = now or datetime.now(UTC)
    data = destination / "data"
    repo = destination / "repo"
    worktree = destination / "repo.wt" / TASK_ID
    data.mkdir(parents=True)
    commit = _write_repository(repo, worktree, code_files=code_files)
    (data / "global-rules").mkdir()
    (data / "global-rules" / "rules.json").write_text(
        json.dumps(_rules(count=4, now=now), indent=2) + "\n", encoding="utf-8"
    )
    names = [MODEL, *(f"{MODEL}-{letter}" for letter in "bcdefgh")]
    profiles = _adapters(data, names=names)
    (data / "vocabulary.json").write_text(
        json.dumps(
            {
                "schema_version": "context.vocabulary-memory/v1alpha1",
                "entities": [
                    {
                        "entity_id": f"entity-{index}",
                        "aliases": [f"entity {index}", f"term-{index}"],
                        "statement": f"Entity {index} is a generated term.",
                        "scope": "global",
                        "confidence": "confirmed",
                        "source": "user",
                        "created_at": _stamp(now),
                        "updated_at": _stamp(now),
                        "superseded_by": None,
                    }
                    for index in range(12)
                ],
                "updated_at": _stamp(now),
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _project(
        data,
        PROJECT_ID,
        repo,
        now=now,
        cards=cards,
        archived=archived,
        journal_lines=journal_lines,
        job_dirs=job_dirs,
        index_prompt_bytes=index_prompt_bytes,
        live_bindings=live_bindings,
        profiles=profiles,
        seed=seed,
        commit=commit,
        worktree=worktree,
        target=True,
    )
    # Peer projects with live reservations: a launch reaps them too.
    for peer in range(peers):
        _project(
            data,
            f"peer-{peer}",
            repo,
            now=now,
            cards=40,
            archived=60,
            journal_lines=max(1000, journal_lines // 60),
            job_dirs=12,
            index_prompt_bytes=index_prompt_bytes,
            live_bindings=2,
            profiles=profiles,
            seed=seed + 100 + peer,
            commit=commit,
            worktree=worktree,
            target=False,
        )
    # A controller lease (the ledger is fenced) and goals, so the prompt
    # carries a goal line as on a real project.
    from .controller_lease import acquire
    from .goals import add_milestone, set_goal

    lease = acquire(
        data, PROJECT_ID, owner=CONTROLLER, ttl_seconds=lease_seconds, token=TOKEN
    )
    set_goal(
        data,
        PROJECT_ID,
        title="Bound dispatch",
        actor=CONTROLLER,
        controller_token=lease["token"],
    )
    for index in range(5):
        add_milestone(
            data,
            PROJECT_ID,
            milestone_id=f"m-{index}",
            title=f"Milestone {index}",
            order=index,
            status="active" if index == 0 else "planned",
            actor=CONTROLLER,
            controller_token=lease["token"],
        )
    # Derived indexes in their steady state, as on an installation in use.
    from . import dispatch_safety
    from .journal_index import _open, refresh

    for path in sorted(data.glob("projects/*/changes.jsonl")):
        connection = _open(path)
        try:
            refresh(connection, path)
        finally:
            connection.close()
    for project_dir in sorted((data / "projects").iterdir()):
        dispatch_safety.refresh(data, project_dir.name)
    (destination / "outbox").mkdir()
    (destination / "code-index").mkdir()
    env = {
        "CONTINUITY_DATA_ROOT": str(data),
        "CONTINUITY_OUTBOX_ROOT": str(destination / "outbox"),
        "CONTINUITY_CODE_INDEX_CACHE": str(destination / "code-index"),
    }
    return {
        "data_root": str(data),
        "control_root": str(repo),
        "worktree": str(worktree),
        "project_id": PROJECT_ID,
        "task_id": TASK_ID,
        "model": MODEL,
        "controller": CONTROLLER,
        "controller_token": lease["token"],
        "env": env,
        "counts": {
            "cards": cards + 1,
            "archived": archived,
            "journal_lines": journal_lines + _HEARTBEAT_TAIL,
            "job_dirs": job_dirs + live_bindings,
            "projects": peers + 1,
            "code_files": code_files,
            "ledger_bytes": _ledger_path(data, PROJECT_ID).stat().st_size,
            "journal_bytes": (
                data / "projects" / PROJECT_ID / "changes.jsonl"
            ).stat().st_size,
        },
    }


def warm_code_index(fixture):
    """Build the code index of the card's worktree inside the fixture cache."""
    from .code_index import build_code_index

    key = "CONTINUITY_CODE_INDEX_CACHE"
    previous = os.environ.get(key)
    os.environ[key] = fixture["env"][key]
    try:
        return build_code_index(fixture["worktree"])
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


__all__ = ["build", "warm_code_index", "PROJECT_ID", "TASK_ID", "MODEL", "CONTROLLER"]
