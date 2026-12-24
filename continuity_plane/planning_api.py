"""One parameter contract for local planning CLI, MCP, and on-demand help."""

from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import os
from pathlib import Path

OPERATIONS = {
    **{
        f"memory.{name}": ("memory", name)
        for name in (
            "note",
            "notes",
            "show",
            "adopt",
            "revoke",
            "grant",
            "consent-revoke",
            "ingest",
            "share",
            "history",
        )
    },
    **{f"profile.{name}": ("profile", name) for name in ("show", "set")},
    "controller.start": ("controller", "start"),
    **{
        f"controller.{name}": ("controller", name)
        for name in (
            "acquire",
            "renew",
            "release",
            "status",
            "reservations",
            "reconcile-host",
        )
    },
    **{f"session.{name}": ("session", name) for name in ("bind", "show", "unbind")},
    **{f"lesson.{name}": ("lesson", name) for name in ("add", "list", "show")},
    **{f"handoff.{name}": ("handoff", name) for name in ("write", "show")},
    **{
        f"project.context-{name}": ("collaboration", "context-" + name)
        for name in ("set", "show")
    },
    "storage.inspect": ("storage", "inspect"),
    "worktree.create": ("worktree", "create"),
    "worktree.recipe": ("worktree", "recipe"),
    **{
        f"quota.{name}": ("quota", name)
        for name in ("record", "report", "handoff", "return")
    },
    **{
        f"rules.{name}": ("rules", name)
        for name in (
            "export",
            "show",
            "check-mirror",
            "attachment",
            "update",
            "history",
            "affected",
            "snapshot-export",
            "snapshot-import",
            "import",
            "context",
            "lint",
            "context-policy",
            "usage",
        )
    },
    **{
        f"reference.{name}": ("reference", name)
        for name in (
            "add",
            "list",
            "show",
            "record",
            "preference",
            "import-tsv",
            "export-tsv",
        )
    },
    **{
        f"todo.{name}": ("todo", name)
        for name in (
            "compile",
            "list",
            "complete",
            "block",
            "link",
            "activate",
            "from-cards",
        )
    },
    **{
        f"worker.queue.{name}": ("worker", "queue", name)
        for name in ("enqueue", "status", "pause", "resume", "cancel", "requeue")
    },
    **{
        f"task.{name}": ("collaboration", "task", name)
        for name in (
            "add",
            "update",
            "list",
            "show",
            "claim",
            "next",
            "close",
            "reopen",
            "archive",
            "bulk-close",
            "release",
            "block",
            "handoff-request",
            "handoff-accept",
            "ready-for-review",
            "request-review",
            "resolve",
        )
    },
    **{
        f"backend.{name}": ("collaboration", "backend", name)
        for name in ("configure", "doctor", "sync", "pending", "replay", "cached")
    },
    **{
        name: ("collaboration", name)
        for name in (
            "packet",
            "changes",
            "wait",
            "recommend",
            "scenarios",
            "doctor",
            "drift",
            "prompt",
            "batch-add",
            "batch-list",
            "status-render",
            "decision-add",
            "decision-list",
            "outbox-replay",
            "repair-events",
        )
    },
    **{
        f"inbox.{name}": ("collaboration", "inbox", name)
        for name in ("send", "list", "ack", "archive", "unread", "wait")
    },
    **{
        name: ("collaboration", name.replace(".", "-"))
        for name in (
            "rule.add",
            "rule.list",
            "commitment.add",
            "commitment.list",
            "commitment.close",
        )
    },
    "project.register": ("collaboration", "register"),
    "whoami": ("whoami",),
    "usage.ingest": ("observe", "ingest-usage"),
    "usage.report": ("observe", "report"),
    "worker.amend": ("worker", "amend"),
    "worker.prepare": ("worker", "prepare"),
    "board.post": ("board", "post"),
    "board.read": ("board", "read"),
    "worker.usage": ("worker", "usage"),
}
ALIASES = {
    f"continuity_todo_{name}": f"todo.{name}"
    for name in ("compile", "list", "complete", "block", "link", "activate")
}
CLI_HELP = {
    "controller.run": ("controller", "run"),
    "controller.clear-reservation": ("controller", "clear-reservation"),
    "controller.clear-operation": ("controller", "clear-operation"),
    "controller.host-capacity": ("controller", "host-capacity"),
    "quota.refresh": ("quota", "refresh"),
    "quota.tick": ("quota", "tick"),
    **{
        f"worker.{n}": ("worker", n)
        for n in (
            "dispatch",
            "resume",
            "handoff",
            "report",
            "configure",
            "clear-policy-review",
            "events",
            "jobs",
            "fallback-policy",
            "completion-hook",
            "background-policy",
            "external-wait",
        )
    },
    "worker.queue.run": ("worker", "queue", "run"),
    "supervisor.run": ("supervisor", "run"),
    "agy.install": ("agy", "install"),
    "agy.status": ("agy", "status"),
    "bridge.install": ("bridge", "install"),
    "task.merged": ("task", "merged"),
    "task.batch-update": ("task", "batch-update"),
    "dispatch-health.show": ("dispatch-health", "show"),
    "dispatch-health.clear": ("dispatch-health", "clear"),
    **{
        f"context.{n}": ("context", n)
        for n in ("index", "lookup", "search", "dependents")
    },
}
ALIASES.update(continuity_collaboration=None)
READ_ACTIONS = {
    "memory.notes",
    "memory.show",
    "memory.history",
    "profile.show",
    "controller.status",
    "controller.reservations",
    "session.show",
    "lesson.list",
    "lesson.show",
    "handoff.show",
    "project.context-show",
    "storage.inspect",
    "worktree.recipe",
    "reference.list",
    "reference.show",
    "rules.export",
    "rules.show",
    "rules.check-mirror",
    "rules.context",
    "rules.lint",
    "rules.attachment",
    "rules.history",
    "rules.affected",
    "rules.usage",
    "worker.prepare",
    "worker.usage",
    "prompt",
    "batch-list",
    "status-render",
    "decision-list",
    "usage.report",
    "worker.queue.status",
    "quota.report",
    "whoami",
    "task.list",
    "task.show",
    "task.next",
    "backend.doctor",
    "backend.pending",
    "backend.cached",
    "todo.list",
    "packet",
    "changes",
    "wait",
    "scenarios",
    "doctor",
    "drift",
    "rule.list",
    "commitment.list",
    "inbox.list",
    "inbox.unread",
    "inbox.wait",
    "board.read",
}
PLURALS = {
    "exit_criteria": "exit_criterion",
    "allowed_files": "allowed_file",
    "preauthorized_effects": "preauthorized_effect",
    "queued_effects": "queued_effect",
}


def _parser(operation):
    from .cli import build_branch_parser

    if operation not in OPERATIONS and operation not in CLI_HELP:
        raise ValueError("unsupported planning operation; use continuity help overview")
    parser = build_branch_parser((OPERATIONS | CLI_HELP)[operation])
    for part in (OPERATIONS | CLI_HELP)[operation]:
        group = next(
            a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
        )
        parser = group.choices[part]
    return parser


def help_for(topic="overview"):
    if topic in {
        "overview",
        "todo",
        "task",
        "collaboration",
        "reference",
        "rules",
        "worker",
        "supervisor",
        "bridge",
        "context",
        "backend",
        "memory",
        "profile",
        "handoff",
        "inbox",
        "dispatch-health",
    }:
        names = [
            name
            for name in (OPERATIONS | CLI_HELP)
            if topic in {"overview", "collaboration"} or name.startswith(topic + ".")
        ]
        return {
            "topic": topic,
            "operations": names,
            "scope": "Local planning by default; configured Gitea tasks use shared Issues/PR via member-local tea. No State claim, provider launch, merge or deployment.",
            "next": "Use continuity help OPERATION for its complete CLI/MCP parameters.",
            "cli_only_operations": list(CLI_HELP),
        }
    parser = _parser(topic)
    parameters = []
    for action in parser._actions:
        if action.dest == "help" or action.help == argparse.SUPPRESS:
            continue
        parameters.append(
            {
                "name": "full" if "--full" in action.option_strings else action.dest,
                "flags": action.option_strings,
                "required": action.required,
                "repeatable": isinstance(action, argparse._AppendAction),
                "type": getattr(
                    action.type,
                    "__name__",
                    "boolean"
                    if isinstance(
                        action, (argparse._StoreTrueAction, argparse._StoreFalseAction)
                    )
                    else "string",
                ),
                "choices": list(action.choices) if action.choices is not None else None,
                "default": action.default,
                "help": action.help,
            }
        )
    return {
        "operation": topic,
        "cli_only": topic in CLI_HELP,
        "parameters": parameters,
        "help": parser.format_help(),
        "mutates_local_metadata": topic not in READ_ACTIONS,
        "shared_backend_effects": "Configured gitea-issues task mutations publish to Issues or request real PR reviews using local member authentication; no merge/deploy authority",
    }


def _brief(value):
    if isinstance(value, dict):
        if value.get("view") == "project-memory":
            from .controller_memory import brief_lines

            return brief_lines(value)
        if value.get("packet_kind") == "controller-start/v1":
            stale = value.get("handoff_stale") or {}
            waiting = value.get("waiting_for_workers", 0)
            job_ends = value.get("unacknowledged_job_ends") or []
            return [
                f"status={value['status']} handoff_revision={value['handoff_revision']} complete={value['complete']} waiting_for_workers={waiting}"
                + (
                    f" handoff_age_days={value['handoff_age_days']}"
                    if value.get("handoff_age_days") is not None
                    else ""
                ),
                *(
                    [
                        f"WAITING FOR WORKERS | {waiting} running/queued job(s) live; do not report a stage finished while work is live"
                    ]
                    if waiting
                    else []
                ),
                *[
                    f"UNACKED JOB END ({item.get('delivery_state')}) | task_id={item.get('task_id')} job_id={item.get('job_id')} status={item.get('status')} -> {item.get('next_action')}"
                    for item in job_ends
                ],
                *(["STALE HANDOFF | " + stale["warning"]] if stale else []),
                *["  commit " + line for line in stale.get("commit_subjects", [])],
                *(
                    [f"  ... {stale['commit_subjects_omitted']} more commits"]
                    if stale.get("commit_subjects_omitted")
                    else []
                ),
                *(
                    [("WAKE MISMATCH | " if value["wake_relay"].get("configured") else "NO WAKE TARGET | ") + value["wake_relay"]["warning"]]
                    if value.get("wake_relay")
                    else []
                ),
                *([value["goal_line"]] if value.get("goal_line") else []),
                "profile="
                + json.dumps(value["profile"], ensure_ascii=False, sort_keys=True),
                "plan: " + str(value.get("plan") or ""),
                "next: " + str(value.get("next_action") or ""),
                "pending=" + json.dumps(value["pending_decisions"], ensure_ascii=False),
                *(value["project_memory"].splitlines() if value.get("project_memory") else []),
                *[r["record_id"] + " | " + r["text"] for r in value["memory"]],
                f"memory_omitted={value['memory_omitted']} shared_conflicts={value['shared_conflicts']}",
                *(
                    [
                        "board: "
                        + ", ".join(
                            f"{row['batch']}={row['unread']} unread"
                            for row in value["board"]
                        )
                        + f"; read with continuity board read --project-id {value['project_id']} --ack"
                    ]
                    if value.get("board")
                    else []
                ),
                value["instruction_boundary"],
                value["observations"],
            ]
        if isinstance(value.get("model_status"), list) and "coverage" in value:
            from .subscription_quota import format_report

            return format_report(value).splitlines()
        if isinstance(value.get("findings"), list) and "strict" in value and "clean" in value:
            from .rules_governance import format_lint

            return format_lint(value).splitlines()
        if value.get("schema_version") == "context.rule-usage/v1alpha1":
            from .rule_usage import table

            return table(value).splitlines()
        if "prompt" in value and "prompt_sha256" in value:
            return [
                f"prompt_sha256={value['prompt_sha256']} rules_digest={value.get('rules_digest')}",
                value["prompt"],
            ]
        if "rules" in value and "rules_digest" in value:
            return [
                f"complete={value.get('complete')} rules={value.get('rule_count')} digest={value['rules_digest']}"
            ] + [_row(r) for r in value["rules"]]
        if "offset_chars" in value and "sha256" in value:
            return [
                f"sha256={value['sha256']} offset={value['offset_chars']} next_offset={value.get('next_offset_chars')} complete={value['complete']}",
                value["text"],
            ]
        if "parameters" in value:
            return [
                value["operation"]
                + (
                    " (CLI only; not a planning MCP action)"
                    if value.get("cli_only")
                    else ""
                ),
                value["help"].strip(),
            ]
        if "amendment" in value and "task_id" in value:
            amendment = value.get("amendment") or {}
            lines = [
                f"task_id={value['task_id']} amendment=#{amendment.get('n')} status={value.get('status')}",
                "delivery: " + str(value.get("delivery") or ""),
            ]
            if value.get("resume_command"):
                lines.append("resume: " + str(value["resume_command"]))
            return lines
        if value.get("status") == "posted" and isinstance(value.get("post"), dict):
            posted = value["post"]
            author = posted.get("author") or {}
            lines = [
                f"posted #{posted.get('seq')} batch={posted.get('batch') or 'none'} "
                f"to={','.join(posted.get('to') or []) or 'nobody'} "
                f"by={author.get('assignee') or '?'}",
                "text: " + str(posted.get("text") or ""),
                "delivery: " + str(value.get("delivery") or ""),
            ]
            return lines
        if value.get("status") == "read" and isinstance(value.get("posts"), list):
            lines = [
                f"board project_id={value.get('project_id')} "
                f"batch={value.get('batch') or 'all'} count={value.get('count')} "
                f"total={value.get('total_matches')} "
                f"next_cursor={value.get('next_cursor')} "
                f"controller_cursor={value.get('controller_cursor')}"
            ]
            for item in value["posts"]:
                author = item.get("author") or {}
                lines.append(
                    f"#{item.get('seq')} {item.get('at')} "
                    f"{author.get('assignee') or '?'}"
                    f"[{author.get('task_id') or 'controller'}] "
                    f"{str(item.get('text') or '').replace(chr(10), ' ')}"
                )
            return lines
        if "operations" in value:
            return [
                value["scope"],
                *[
                    name
                    + (
                        " (CLI only)"
                        if name in value.get("cli_only_operations", [])
                        else ""
                    )
                    for name in value["operations"]
                ],
                value["next"],
            ]
        if "read_model" in value and isinstance(value.get("observed"), dict):
            observed = value["observed"]
            changed = len(observed.get("changed_cards", []))
            total = observed.get("changed_cards_total", changed)
            declared = value.get("declared") or {}
            pending = declared.get("pending_decisions") or []
            attention = observed.get("attention") or []
            inbox = observed.get("inbox", {})
            inbox_hint = (
                f"unread={inbox.get('count', 0)} {inbox.get('unit', 'inbox messages')} "
                f"scope={inbox.get('scope', 'unknown')} oldest={inbox.get('oldest_at')}; "
                f"bulk-ack: {inbox.get('bulk_ack_command', 'continuity collaboration inbox ack --before TIME --limit 1000')}; "
                f"ack-one: {inbox.get('acknowledge_command', 'continuity collaboration inbox ack')}; "
                f"archive-after-ack: {inbox.get('archive_command', 'continuity collaboration inbox archive --limit 1000')}"
            )
            return [
                f"handoff revision={value.get('revision', 0)} as_of={observed.get('as_of')} running={observed.get('running_workers_total', 0)} attention={len(attention)} changed_cards={changed}/{total} remaining_changed_cards={max(0, total - changed)}",
                f"unread={inbox.get('count', 0)} {inbox.get('unit', 'inbox messages')} scope={inbox.get('scope', 'unknown')} oldest={inbox.get('oldest_at')}",
                *[f"PENDING DECISION | {str(item)[:320]}" for item in pending],
                *[_row(r) for r in attention],
                "plan: " + _clip_bytes(declared.get("plan") or value.get("plan"), 4096),
                "next: " + str(declared.get("next_action") or value.get("next_action") or "")[:240],
                inbox_hint,
                *_retention_brief_lines(inbox),
                *[
                    _row(r)
                    for r in observed.get("changed_cards", [])
                    if r.get("task_id") not in {a.get("task_id") for a in attention}
                ],
                "Read JSON for declared/observed provenance and omitted details.",
            ]
        if (
            "lease" in value
            and "reservation_counts" in value
            and "channel_capacity" in value
        ):
            lease = value.get("lease") or {}
            lines = [
                f"enabled={value.get('enabled')} read_only={value.get('read_only')} owner={lease.get('owner') or 'none'} expires_at={lease.get('expires_at')}"
            ]
            lines.extend(_capacity_brief_lines(value))
            return lines
        if value.get("status") == "correction-needed":
            return [
                f"CORRECTION NEEDED ({value.get('correction')}/{value.get('max_corrections')}): {value.get('reason')}",
                str(value.get("next_action") or ""),
            ]
        details = value.get("details")
        if isinstance(details, dict) and (
            details.get("amendments")
            or isinstance(value.get("review"), dict)
            or isinstance(details.get("submission"), dict)
        ):
            lines = [_row(value)]
            submission = details.get("submission")
            if isinstance(submission, dict):
                checks = ",".join(submission.get("required_check_ids") or []) or "none"
                lines.append(
                    "submission: state=" + str(submission.get("state", "unknown"))
                    + " result=" + str(submission.get("result", "unknown"))
                    + " commit=" + str(submission.get("commit") or "none")
                    + " integration_commit=" + str(submission.get("integration_commit") or "none")
                    + " required_checks=" + checks
                    + " check_digest=" + str(submission.get("check_definition_sha256") or "none")
                )
                records = details.get("verification_records") or []
                same_sha = next(
                    (
                        item
                        for item in reversed(records)
                        if isinstance(item, dict)
                        and item.get("authority") == "dispatcher-observed"
                        and item.get("commit") == submission.get("commit")
                    ),
                    None,
                )
                if same_sha:
                    checks_summary = ", ".join(
                        f"{item.get('name')}={item.get('status')}"
                        for item in same_sha.get("checks", [])
                        if isinstance(item, dict) and item.get("required")
                    ) or "no required checks"
                    lines.append("same-SHA checks: " + checks_summary)
                else:
                    lines.append("same-SHA checks: no dispatcher evidence")
                if submission.get("held_reason"):
                    lines.append("submission hold: " + str(submission["held_reason"])[:512])
                if submission.get("next_action"):
                    lines.append("submission next: " + str(submission["next_action"])[:240])
            review = value.get("review")
            if isinstance(review, dict):
                verdict_label = review.get("verdict") or review.get("state") or "unknown"
                summary_line = f"review: verdict={verdict_label}"
                if review.get("stale"):
                    summary_line += " (stale)"
                if review.get("reviewer"):
                    summary_line += f" reviewer={review['reviewer']}"
                lines.append(summary_line)
                for finding in review.get("findings") or []:
                    if not isinstance(finding, dict):
                        continue
                    loc = f"{finding.get('file', '')}:{finding['line']}" if finding.get("line") else str(finding.get("file", ""))
                    lines.append(f"  finding [{finding.get('severity')}] {loc} — {finding.get('summary')}")
                not_verified = review.get("not_verified") or []
                if not_verified:
                    lines.append("  not_verified: " + "; ".join(str(x) for x in not_verified))
            for item in details.get("amendments") or []:
                if item.get("delivered_at"):
                    state = (
                        "delivered_to_job=" + str(item.get("delivered_to_job"))
                        + " delivered_at=" + str(item.get("delivered_at"))
                    )
                else:
                    state = "pending"
                lines.append(
                    f"amendment #{item.get('n')} at {item.get('at')} "
                    f"by {item.get('actor')} {state}: "
                    f"{str(item.get('text') or '')[:240]}"
                )
            return lines
        rows = next(
            (
                value[k]
                for k in ("items", "tasks", "changes", "messages", "matches")
                if isinstance(value.get(k), list)
            ),
            None,
        )
        if rows is not None:
            heading = f"status={value.get('status', 'ok')} count={len(rows)}"
            if value.get("truncated"):
                totals = [
                    value[k]
                    for k in (
                        "total_items",
                        "total_tasks",
                        "total_changes",
                        "total_messages",
                        "total_matches",
                    )
                    if isinstance(value.get(k), int)
                ]
                total = max(totals or [len(rows)])
                heading += f" total={total} remaining={max(0, total - len(rows))} truncated=true"
                heading += " [narrow filters or increase max_output_bytes]"
            if "next_cursor" in value:
                heading += f" next_cursor={value['next_cursor']} timed_out={value.get('timed_out', False)}"
            if value.get("ack_revision"):
                heading += " ack_revision=" + value["ack_revision"]
            if value.get("has_more"):
                heading += " has_more=true"
            if "waiting_for_workers" in value:
                heading += f" waiting_for_workers={value['waiting_for_workers']}"
            if isinstance(value.get("consumer"), dict):
                heading += f" consumer={value['consumer']['name']} acknowledged_cursor={value['consumer']['acknowledged_cursor']}"
            extra_lines = [
                f"UNACKED JOB END ({item.get('delivery_state')}) | task_id={item.get('task_id')} job_id={item.get('job_id')} status={item.get('status')} -> {item.get('next_action')}"
                for item in (value.get("unacknowledged_job_ends") or [])
                if isinstance(item, dict)
            ]
            extra_lines += _retention_brief_lines(value)
            return [heading, *_capacity_brief_lines(value), *extra_lines, *[_row(row) for row in rows]]
        return [_row(value)]
    if isinstance(value, list):
        return [f"count={len(value)}"] + [_row(row) for row in value]
    return [str(value)]


def _retention_brief_lines(value: dict) -> list[str]:
    return [
        f"INBOX NEARLY FULL | recipient={item.get('recipient')} "
        f"{item.get('unacknowledged')}/{item.get('limit')} unacknowledged -> {item.get('command')}"
        for item in (value.get("retention_warnings") or [])
    ]


def _capacity_brief_lines(value: dict) -> list[str]:
    lines = []
    channels = value.get("channel_capacity") or []
    if channels:
        parts = []
        for c in channels:
            lim = "-" if c.get("limit") is None else str(c["limit"])
            tags = []
            if c.get("paused_accounts"):
                tags.append("paused:" + ",".join(c["paused_accounts"]))
            elif c.get("full"):
                tags.append("full")
            suffix = f" [{' '.join(tags)}]" if tags else ""
            parts.append(f"{c['channel']} {c['live']}/{lim}{suffix}")
        lines.append("channels: " + ", ".join(parts))
    models = [
        m
        for m in (value.get("model_capacity") or [])
        if m.get("limit") is not None or m.get("live")
    ]
    if models:
        lines.append(
            "models: "
            + ", ".join(
                f"{m['model']} {m['live']}/{'-' if m.get('limit') is None else m['limit']}"
                + (" [paused]" if m.get("paused") else (" [full]" if m.get("full") else ""))
                for m in models
            )
        )
    for ap in value.get("account_pauses") or []:
        lines.append(
            f"account-paused: {ap['account']} | {ap.get('failure_class')} | "
            f"channels={','.join(ap.get('channels') or ())} "
            f"models={','.join(ap.get('models') or ())} | "
            f"reset={ap.get('available_at') or 'unknown'}"
        )
    for mp in value.get("model_pauses") or []:
        lines.append(
            f"model-paused: {mp.get('model')} | {mp.get('failure_class')} | "
            f"channel={mp.get('channel')} | reset={mp.get('available_at') or 'unknown'}"
        )
    return lines


def _row(row):
    if not isinstance(row, dict):
        return str(row)
    if "reference_id" in row:
        fields = [
            row.get("scope"),
            row["reference_id"],
            row.get("review_status"),
            row.get("title"),
            row.get("source"),
            row.get("version"),
            row.get("section"),
        ]
        if row.get("review_due"):
            fields.append("review-due")
        return " | ".join(str(v).replace("\n", " ") for v in fields if v)
    identity = (
        row.get("record_id")
        or row.get("rule_id")
        or row.get("task_id")
        or row.get("item_id")
        or row.get("message_id")
        or row.get("project_id")
        or ""
    )
    status = row.get("execution_state") or row.get("status") or row.get("event") or ""
    title = (
        row.get("title")
        or row.get("next_action")
        or row.get("text")
        or row.get("reason")
        or ""
    )
    if not identity and not status and not title:
        return json.dumps(row, ensure_ascii=False, sort_keys=True)
    line = " | ".join(str(v).replace("\n", " ") for v in (identity, status, title) if v)
    if "job_id" in row and (row.get("channel") or row.get("model")):
        parts = []
        if row.get("channel"):
            parts.append(f"channel={row['channel']}")
        if row.get("model"):
            parts.append(f"model={row['model']}")
        line += " | " + " ".join(parts)
    live = row.get("liveness")
    if isinstance(live, dict):
        bits = [f"runner={live.get('runner')}" + (f"({live['runner_pid']})" if live.get("runner_pid") else "")]
        bits.append(f"worker={live.get('worker')}" + (f"({live['worker_pid']})" if live.get("worker_pid") else ""))
        if live.get("idle_seconds") is not None:
            bits.append(f"silent={live['idle_seconds']}s")
        if live.get("waiting"):
            bits.append(f"waiting={live['waiting']}")
        line += " | " + " ".join(bits)
    if row.get("kill_guard"):
        from .worker_kill_guard import note

        line += " | " + str(note(row["kill_guard"]))
    if isinstance(row.get("usage"), dict):
        from .job_trace import usage_short

        line += " | " + usage_short(row["usage"])
    if row.get("assignee"):
        line += " | " + str(row["assignee"])
    if row.get("blocked_reason"):
        line += " | blocked: " + str(row["blocked_reason"])[:240]
    review = row.get("review")
    if isinstance(review, dict):
        if review.get("stale"):
            verdict_val = review.get("verdict")
            line += f" | review stale (was {verdict_val})" if verdict_val else " | review stale"
        elif review.get("verdict"):
            line += f" | verdict={review['verdict']}"
    if row.get("next_action") and row.get("title"):
        line += " -> " + str(row["next_action"]).replace("\n", " ")
    if row.get("attachment"):
        line += (
            " | attachment="
            + row["attachment"]["sha256"]
            + " "
            + row["attachment"]["read_command"]
        )
    if row.get("evidence_gaps"):
        line += " | EVIDENCE GAPS: " + ", ".join(row["evidence_gaps"])
    if row.get("planning_warnings"):
        line += " | NOTE: " + "; ".join(row["planning_warnings"])
    if row.get("authority") == "gitea-issue":
        line += (
            " | revision="
            + str(row.get("remote_revision", ""))
            + " | coordination-only, exclusive=false"
        )
    for flag in ("review_requested", "handoff_requested", "dependencies_ready"):
        if row.get(flag):
            line += " | " + flag
    if row.get("conflict_count"):
        line += " | conflicts=" + str(row["conflict_count"])
    return line


def _clip_bytes(value, limit):
    return str(value or "").encode()[:limit].decode("utf-8", "ignore")


def _critical_handoff(value, budget=None):
    declared = value.get("declared") or {}
    observed = value.get("observed") or {}
    pending = list(declared.get("pending_decisions") or [])
    attention = list(observed.get("attention") or [])
    candidates = []
    # The plan keeps up to 4 KiB while the budget allows; it shrinks with the rest.
    for pending_limit, attention_limit, text_limit, plan_limit in (
        (4, 8, 320, 4096),
        (3, 5, 240, 480),
        (2, 3, 160, 320),
        (1, 2, 100, 200),
        (1, 2, 64, 128),
        (1, 2, 48, 96),
        (1, 2, 32, 64),
        (1, 1, 64, 128),
        (1, 1, 48, 96),
    ):
        candidate = {
            "revision": value.get("revision", 0),
            "declared": {
                "plan": _clip_bytes(declared.get("plan"), plan_limit),
                "next_action": str(declared.get("next_action") or "")[:text_limit],
                "pending_decisions": [
                    str(item)[:text_limit] for item in pending[:pending_limit]
                ],
                "pending_decisions_total": len(pending),
            },
            "observed": {
                "as_of": observed.get("as_of"),
                "attention": [
                    {
                        key: (
                            str(row.get(key))[:text_limit]
                            if key in {"title", "reason"}
                            else row.get(key)
                        )
                        for key in (
                            "kind",
                            "task_id",
                            "status",
                            "reason",
                            "failure_class",
                        )
                        if row.get(key) is not None
                    }
                    for row in attention[:attention_limit]
                ],
                "attention_total": len(attention),
                "inbox": {
                    key: (observed.get("inbox") or {}).get(key)
                    for key in (
                        "count",
                        "unit",
                        "scope",
                        "oldest_at",
                        "acknowledge_command",
                        "retention_warnings",
                    )
                    if (observed.get("inbox") or {}).get(key) is not None
                },
                "change_cursor": observed.get("change_cursor"),
            },
            "truncated": True,
            "details_omitted": True,
            "priority": "pending-decisions-and-blocked-failed-attention-first",
        }
        candidates.append(candidate)
        if (
            budget is None
            or len(json.dumps(candidate, ensure_ascii=False, sort_keys=True).encode())
            <= budget
        ):
            return candidate
    return candidates[-1]


def render(value, *, format="json", max_output_bytes=8192):
    if type(max_output_bytes) is not int or not 1024 <= max_output_bytes <= 131072:
        raise ValueError("max_output_bytes must be between 1024 and 131072")
    if format not in {"json", "brief"}:
        raise ValueError("format must be json or brief")
    budget = max_output_bytes - 1  # reserve the CLI newline
    if format == "brief":
        text = "\n".join(_brief(value))
        if len(text.encode()) > budget:
            suffix = "\n[output truncated; narrow filters or increase max_output_bytes]"
            text = (
                text.encode()[: budget - len(suffix.encode())].decode("utf-8", "ignore")
                + suffix
            )
        return text
    view = copy.deepcopy(value)
    while True:
        text = json.dumps(view, ensure_ascii=False, sort_keys=True)
        if len(text.encode()) <= budget:
            return text
        if isinstance(view, dict) and isinstance(view.get("observed"), dict):
            view["details_omitted"] = True
            view["truncated"] = True
            if "snapshot_scene" in view:
                del view["snapshot_scene"]
                continue
            if "scene" in view:
                del view["scene"]  # Compatibility alias, not a second observation.
                continue
            observed = view["observed"]
            field = next(
                (
                    k
                    for k in (
                        "changes_since_handoff",
                        "recent_batches",
                        "approved_decisions",
                        "changed_cards",
                        "workers",
                        "native_workers",
                        "reports",
                        "drift",
                    )
                    if observed.get(k)
                ),
                None,
            )
            if field:
                # Plain history is discarded before attention. Blocked,
                # failed and report-without-card-update rows live in attention.
                if field in {
                    "changes_since_handoff",
                    "recent_batches",
                    "approved_decisions",
                }:
                    observed[field].clear()
                else:
                    observed[field].pop()
                continue
            critical = _critical_handoff(view, budget)
            if critical != view:
                view = critical
                continue
        if isinstance(view, list):
            view = {"items": view, "total_items": len(view), "truncated": True}
        elif isinstance(view, dict):
            key = next(
                (
                    k
                    for k in (
                        "items",
                        "tasks",
                        "changes",
                        "parameters",
                        "messages",
                        "matches",
                    )
                    if isinstance(view.get(k), list) and view[k]
                ),
                None,
            )
            if key:
                view.setdefault("total_" + key, len(view[key]))
                view[key].pop()
                view["truncated"] = True
                if key == "changes":
                    view["next_cursor"] = (
                        view[key][-1]["cursor"] if view[key] else view.get("since", 0)
                    )
            else:
                essential = {
                    k: v
                    for k, v in view.items()
                    if k
                    in {
                        "task_id",
                        "item_id",
                        "status",
                        "queue_id",
                        "project_id",
                        "next_cursor",
                        "total_items",
                        "total_tasks",
                        "total_changes",
                        "timed_out",
                        "revision",
                        "next_action",
                        "remote_revision",
                        "operation_id",
                        "issue_number",
                        "issue_url",
                        "assignee",
                        "worktree",
                        "branch",
                        "authority",
                        "exclusive",
                        "claim_guarantee",
                        "ack_revision",
                    }
                }
                essential.update(
                    truncated=True,
                    details_omitted=True,
                    hint="Increase max_output_bytes for complete fields.",
                )
                if isinstance(essential.get("next_action"), str):
                    essential["next_action"] = essential["next_action"][:240]
                if essential == view:
                    raise ValueError("output identifiers exceed budget")
                view = essential
        else:
            view = {"truncated": True, "hint": "Increase max_output_bytes"}


def execute(operation, parameters=None, *, root=None, project_id=None, data_root=None):
    """Invoke an allowlisted metadata command in-process, never a shell/worker."""
    from .cli import main
    from .collaboration_registry import list_projects, resolve_project

    if operation not in OPERATIONS:
        raise ValueError(
            "This operation is CLI-only; planning MCP never starts providers or installs host configuration"
        )

    parser = _parser(operation)
    parameters = {str(k).replace("-", "_"): v for k, v in (parameters or {}).items()}
    if operation in {"memory.adopt", "memory.revoke"}:
        channel = parameters.get("channel")
        if channel is not None and not isinstance(channel, str):
            raise ValueError("memory decisions from planning MCP must use channel=mcp")
        if channel not in {None, "mcp"}:
            raise ValueError("memory decisions from planning MCP must use channel=mcp")
        caller = os.environ.get("CONTINUITY_ASSIGNEE")
        requested_actor = parameters.get("actor")
        if requested_actor is not None and not isinstance(requested_actor, str):
            raise ValueError("memory decision actor conflicts with MCP caller identity")
        if caller and requested_actor not in {None, caller}:
            raise ValueError("memory decision actor conflicts with MCP caller identity")
        parameters["actor"] = caller
        parameters["channel"] = "mcp"
        environment_session = os.environ.get("CONTINUITY_SESSION_ID") or os.environ.get(
            "CODEX_SESSION_ID"
        )
        if environment_session:
            parameters["session_id"] = environment_session
        else:
            parameters.setdefault("session_id", None)
    if operation == "wait" and isinstance(parameters.get("event"), str):
        # Older MCP callers supplied one string before --event was repeatable.
        parameters["event"] = [parameters["event"]]
    if operation == "inbox.wait":
        if parameters.get("follow"):
            raise ValueError("inbox.wait --follow is CLI-only; MCP waits for one bounded message")
        timeout = parameters.get("timeout_seconds", 30)
        if timeout is None or type(timeout) not in (int, float) or not 0 <= timeout <= 30:
            raise ValueError("MCP inbox.wait timeout_seconds must be between 0 and 30")
        parameters["timeout_seconds"] = timeout
    if operation == "status-render" and parameters.get("output"):
        raise ValueError(
            "status file output is CLI-only; planning MCP returns the read-only projection"
        )
    if operation == "quota.return" and parameters.get("execute"):
        raise ValueError(
            "executing a provider handoff is CLI-only; planning MCP can preview it"
        )
    if operation == "worker.usage" and parameters.get("rescan"):
        raise ValueError(
            "worker.usage --rescan is CLI-only; planning MCP reports the stored usage"
        )
    if operation == "worker.usage" and str(parameters.get("format")) == "text":
        raise ValueError("worker.usage format=text is CLI-only; planning MCP returns JSON")
    if operation == "rules.usage" and parameters.get("rescan"):
        raise ValueError(
            "rules.usage --rescan is CLI-only; planning MCP reports the stored reads"
        )
    if operation == "rules.usage" and str(parameters.get("format")) == "text":
        raise ValueError("rules.usage format=text is CLI-only; planning MCP returns JSON")
    if "full" in parameters:
        full = parameters.pop("full")
        if type(full) is not bool:
            raise ValueError("full must be boolean")
        if "summary" in parameters and parameters["summary"] != (not full):
            raise ValueError("conflicting full and summary")
        parameters["summary"] = not full
    for key in ("root", "project_id", "data_root"):
        if key in parameters:
            value = parameters.pop(key)
            current = {"root": root, "project_id": project_id, "data_root": data_root}[
                key
            ]
            if current is not None and current != value:
                raise ValueError(f"conflicting {key}")
            if key == "root":
                root = value
            elif key == "project_id":
                project_id = value
            else:
                data_root = value
    if root is not None and (not isinstance(root, str) or not Path(root).is_absolute()):
        raise ValueError("root must be an absolute project path")
    if data_root is not None and (
        not isinstance(data_root, str) or not Path(data_root).is_absolute()
    ):
        raise ValueError("data_root must be an absolute path")
    registration = resolve_project(root, data_root) if root else None
    if project_id and registration and registration["project_id"] != project_id:
        raise ValueError("root and project_id refer to different projects")
    if project_id and root is None:
        registration = next(
            (p for p in list_projects(data_root) if p["project_id"] == project_id), None
        )
        root = registration["control_root"] if registration else None
    project_id = project_id or (registration or {}).get("project_id")
    if operation != "scenarios" and root is None:
        raise ValueError("supply root or a registered project_id")
    if operation == "project.register":
        existing = next(
            (p for p in list_projects(data_root) if p["project_id"] == project_id), None
        )
        if (
            existing
            and Path(existing["control_root"]).resolve() != Path(root).resolve()
        ):
            raise ValueError("project_id is already registered at a different root")
        if (
            parameters.get("control_root")
            and Path(parameters["control_root"]).resolve() != Path(root).resolve()
        ):
            raise ValueError("root and control_root refer to different projects")
    if (
        operation.startswith("todo.") is False
        and not operation.startswith("reference.")
        and not operation.startswith("usage.")
        and not operation.startswith("rules.")
        and not operation.startswith("worker.")
        and operation not in {"scenarios", "project.register", "whoami"}
        and project_id is None
    ):
        raise ValueError(
            "project is not registered; use project.register or supply project_id"
        )
    actions = {a.dest: a for a in parser._actions if a.dest not in {"help", "controller_token_file"}}
    if "format" in actions:
        parameters.setdefault("format", "json")
    for key, value in (
        ("root", root),
        ("project_id", project_id),
        ("data_root", data_root),
    ):
        if value is not None and key in actions:
            if key in parameters and parameters[key] != value:
                raise ValueError(f"conflicting {key}")
            parameters[key] = value
    if operation == "project.register" and "control_root" not in parameters:
        parameters["control_root"] = root
    controller_token = None
    argv = list(OPERATIONS[operation])
    for key, value in parameters.items():
        key = PLURALS.get(key.replace("-", "_"), key.replace("-", "_"))
        if key not in actions:
            aliases = {
                flag[2:].replace("-", "_"): a.dest
                for a in parser._actions
                for flag in a.option_strings
                if flag.startswith("--")
            }
            key = aliases.get(key, key)
        if key not in actions:
            raise ValueError(
                f"unsupported parameter {key}; use continuity_help({operation})"
            )
        if value is None:
            continue
        if key == "controller_token":
            if not isinstance(value, str):
                raise ValueError("controller_token must be a string")
            controller_token = value
            continue
        action = actions[key]
        flag = next((f for f in action.option_strings if f.startswith("--")), None)
        if flag is None:
            raise ValueError(f"positional parameter {key} is not supported")
        if isinstance(action, (argparse._StoreTrueAction, argparse._StoreFalseAction)):
            if type(value) is not bool:
                raise ValueError(f"{key} must be boolean")
            if value == isinstance(action, argparse._StoreTrueAction):
                argv.append(flag)
        elif isinstance(action, argparse._AppendAction):
            if not isinstance(value, list):
                raise ValueError(f"{key} must be a list")
            for entry in value:
                if isinstance(entry, (dict, list)):
                    raise ValueError(f"{key} entries must be scalar")
                argv.append(f"{flag}={entry}")
        else:
            if isinstance(value, (dict, list)):
                raise ValueError(f"{key} must be scalar")
            argv.append(f"{flag}={value}")
    output, error = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
        try:
            code = main(argv, controller_token=controller_token)
        except SystemExit as exc:
            raise ValueError(
                error.getvalue().strip() or f"invalid parameters for {operation}"
            ) from exc
    text = output.getvalue().strip()
    if code not in {0, 2}:
        raise ValueError(f"{operation} failed with code {code}")
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{operation} did not return JSON") from exc
    return value


def tool_definitions():
    scope = {
        "root": {"type": "string", "minLength": 1},
        "project_id": {"type": "string", "minLength": 1},
        "data_root": {"type": "string", "minLength": 1},
        "executor_id": {
            "type": "string",
            "minLength": 1,
            "description": "Stable planning identity across connections, not native account authentication",
        },
        "format": {"enum": ["brief", "json"]},
        "max_output_bytes": {"type": "integer", "minimum": 1024, "maximum": 131072},
    }
    return [
        {
            "name": "continuity_help",
            "description": "Discover exact planning parameters from the CLI contract. Start with overview, then a specific operation. Read-only; no project claim.",
            "annotations": {
                "readOnlyHint": True,
                "destructiveHint": False,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "topic": {"type": "string", "default": "overview"},
                    "format": scope["format"],
                    "max_output_bytes": scope["max_output_bytes"],
                },
            },
        },
        {
            "name": "continuity_plan",
            "description": "Use for operations without their own tool (todo, rules, references, lessons, quota, queue, batches, decisions, memory). Parameters: continuity_help(topic=action).",
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": False,
                "openWorldHint": True,
            },
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["action"],
                "properties": {
                    **scope,
                    # A plain string keeps every request small; execute()
                    # rejects unknown actions and continuity_help lists them.
                    "action": {
                        "type": "string",
                        "description": "e.g. todo.list, rules.export, quota.report; full list: continuity_help()",
                    },
                    "parameters": {"type": "object", "default": {}},
                },
            },
        },
    ]


def extend_tools(legacy):
    for tool in legacy:
        if tool["name"] in ALIASES:
            properties = tool["inputSchema"]["properties"]
            properties.update(
                data_root={"type": "string"},
                project_id={"type": "string"},
                executor_id={"type": "string", "minLength": 1},
                format={"enum": ["json", "brief"]},
                max_output_bytes={
                    "type": "integer",
                    "minimum": 1024,
                    "maximum": 131072,
                },
            )
            tool["inputSchema"]["required"] = [
                k for k in tool["inputSchema"].get("required", []) if k != "root"
            ]
            tool["description"] += (
                " Full parameter help: continuity_help; root or project_id."
            )
            if tool["name"] == "continuity_todo_compile":
                properties["prompt"]["maxLength"] = 24000
            operation = ALIASES[tool["name"]]
            if operation is not None:
                for spec in help_for(operation)["parameters"]:
                    name = spec["name"]
                    if name in properties:
                        continue
                    types = {"int": "integer", "float": "number", "boolean": "boolean"}
                    schema = {"type": types.get(spec["type"], "string")}
                    if spec["choices"] is not None:
                        schema["enum"] = spec["choices"]
                    if spec["repeatable"]:
                        schema = {"type": "array", "items": schema}
                    properties[name] = schema
            if tool["name"] == "continuity_collaboration":
                annotations = dict(tool.get("annotations") or {})
                annotations["openWorldHint"] = True
                tool["annotations"] = annotations
                tool["description"] += (
                    " Configured Gitea projects read shared Issues via member-local tea."
                )
                properties.update(
                    status={"type": "string"},
                    lane_id={"type": "string"},
                    updated_after={"type": "string"},
                    all={"type": "boolean"},
                    audience={"type": "string"},
                    max_entities={"type": "integer", "minimum": 1, "maximum": 10},
                )
    for name, operation, needed in (
        ("continuity_todo_link", "todo.link", ["item_id", "task_id"]),
        ("continuity_todo_activate", "todo.activate", ["item_id", "reason"]),
    ):
        legacy.append(
            {
                "name": name,
                "description": f"Local {operation}; no State claim. Use continuity_help for all parameters.",
                "annotations": {
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "openWorldHint": False,
                },
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": needed,
                    "properties": {
                        "root": {"type": "string"},
                        "project_id": {"type": "string"},
                        "data_root": {"type": "string"},
                        "executor_id": {"type": "string", "minLength": 1},
                        **(
                            {"session_id": {"type": "string"}}
                            if operation == "todo.activate"
                            else {}
                        ),
                        **{key: {"type": "string", "minLength": 1} for key in needed},
                        "format": {"enum": ["brief", "json"]},
                        "max_output_bytes": {
                            "type": "integer",
                            "minimum": 1024,
                            "maximum": 131072,
                        },
                    },
                },
            }
        )
    return legacy + tool_definitions()



def bind_controller(operation, parameters, data_root, project_id, root):
    """A verified lease can identify the caller behind an MCP bridge."""
    from .controller_lease import active_owner, require
    from .collaboration_registry import resolve_project

    if operation not in {
        "task.update", "task.close", "task.archive", "task.reopen", "task.bulk-close",
        "handoff.write", "worker.dispatch", "worker.handoff", "context.set",
    }:
        return False
    token = parameters.get("controller_token", os.environ.get("CONTINUITY_CONTROLLER_TOKEN"))
    if token is None:
        return False
    if not isinstance(token, str) or not token:
        raise ValueError("controller token must be a nonempty string")
    data_root = data_root or parameters.get("data_root")
    project_id = project_id or parameters.get("project_id")
    root = root or parameters.get("root")
    if not project_id and root:
        project_id = (resolve_project(root, data_root) or {}).get("project_id")
    if not project_id:
        return False
    key = "actor" if operation.startswith("task.") else "controller"
    owner = parameters.get(key) or active_owner(data_root, project_id)
    if not require(data_root, project_id, owner, token):
        return False
    parameters[key] = owner
    parameters["controller_token"] = token
    return True


def apply_identity(
    operation, parameters, explicit_executor, executor, data_root, project_id, root
):
    """Bind actor/assignee to the caller's stable identity (shared by all MCP tools)."""
    if explicit_executor is None and bind_controller(operation, parameters, data_root, project_id, root):
        return
    # Caller identity and target assignment are different. Controllers may
    # create/delegate cards without becoming their executor. Explicit
    # executor_id retains the stricter worker identity contract.
    controller_delegation = (
        operation in {"task.add", "task.update"}
        and os.environ.get("CONTINUITY_ROLE") == "controller"
        and (
            explicit_executor is None
            or explicit_executor == os.environ.get("CONTINUITY_ASSIGNEE")
        )
    )
    from .gitea_cli import is_shared_project

    shared = is_shared_project(data_root, project_id, root)
    if executor and not shared and operation in {"task.add", "task.update"}:
        if parameters.get("actor") not in (None, executor):
            raise ValueError("actor conflicts with stable executor_id")
        parameters["actor"] = executor
    if executor and operation in {"task.close", "task.reopen", "task.archive", "task.bulk-close"}:
        parameters.setdefault("actor", executor)
    if (
        executor
        and not shared
        and not controller_delegation
        and operation in {"task.add", "task.update", "task.claim", "todo.activate"}
        and not (operation == "task.update" and parameters.get("unassign"))
    ):
        if parameters.get("assignee") not in {None, executor}:
            raise ValueError(
                "assignee conflicts with stable executor_id; use an explicit audited CLI reassignment"
            )
        if operation == "task.add" and parameters.get("assignee") is None:
            # Creating a card is planning, not claiming it: a card without an
            # explicit assignee stays unassigned and queued for every caller.
            # The caller is still recorded as actor/creator above.
            return
        parameters["assignee"] = executor


def handle_tool(name, arguments):
    original = dict(arguments)
    arguments = dict(arguments)
    format = arguments.pop(
        "format", "brief" if name in {"continuity_help", "continuity_plan"} else "json"
    )
    default_budget = (
        65536
        if name == "continuity_plan"
        and arguments.get("action")
        in {
            "quota.report",
            "rules.export",
            "rules.history",
            "rules.attachment",
            "task.show",
        }
        else 8192
    )
    budget = arguments.pop("max_output_bytes", default_budget)
    render({}, format=format, max_output_bytes=budget)  # validate before any mutation
    if name == "continuity_help":
        value = help_for(arguments.pop("topic", "overview"))
        if arguments:
            raise ValueError("unsupported help arguments")
    else:
        root = arguments.pop("root", None)
        project_id = arguments.pop("project_id", None)
        data_root = arguments.pop("data_root", None)
        explicit_executor = arguments.pop("executor_id", None)
        executor = explicit_executor or os.environ.get("CONTINUITY_ASSIGNEE")
        if executor is not None:
            from .collaboration_registry import _ASSIGNEE_RE

            if not isinstance(executor, str) or not _ASSIGNEE_RE.fullmatch(executor):
                raise ValueError("executor_id must be a valid stable assignee")
        if name == "continuity_plan":
            operation = arguments.pop("action")
            parameters = arguments.pop("parameters", {})
            if arguments:
                raise ValueError("unsupported planning arguments")
        elif name == "continuity_collaboration":
            operation = {
                "packet": "packet",
                "changes": "changes",
                "rules": "rule.list",
                "commitments": "commitment.list",
                "tasks": "task.list",
            }.get(arguments.pop("action", None))
            parameters = arguments
            arguments = {}
        else:
            operation = ALIASES[name]
            parameters = arguments
            arguments = {}
        if not isinstance(parameters, dict):
            raise ValueError("parameters must be an object")
        parameters = dict(parameters)
        private_context = (
            operation.startswith("memory.")
            or operation.startswith("profile.")
            or operation == "controller.start"
            or (operation == "handoff.write" and parameters.get("capture_member"))
        )
        if private_context and not (
            operation in {"profile.show", "controller.start"}
            and parameters.get("public_only") is True
        ):
            if os.environ.get("CONTINUITY_PRIVATE_MEMORY_MCP") != "1":
                raise ValueError(
                    "private memory MCP is disabled; run on the owning host via CLI, or explicitly authorize this local stdio server with CONTINUITY_PRIVATE_MEMORY_MCP=1; never expose it across accounts"
                )
            from .controller_memory import member

            if any(
                parameters.get(k) not in {None, member()}
                for k in ("member", "capture_member")
            ):
                raise ValueError(
                    "private MCP context belongs to the configured local member"
                )
        if (
            root is None
            and project_id is None
            and data_root is None
            and not {"root", "project_id", "data_root"} & set(parameters)
        ):
            from .mcp_roots import default_project_id

            # Only the MCP client's declared workspace root fills a missing
            # project here; without it the call still needs root or project_id.
            project_id = default_project_id()
        apply_identity(
            operation, parameters, explicit_executor, executor, data_root, project_id, root
        )
        requested_format = parameters.pop("format", None)
        if requested_format is not None:
            if "format" in original and requested_format != format:
                raise ValueError("conflicting output format")
            format = requested_format
        if "max_output_bytes" in parameters:
            requested_budget = parameters.pop("max_output_bytes")
            render({}, max_output_bytes=requested_budget)
            budget = min(budget, requested_budget)
        render({}, format=format, max_output_bytes=budget)
        actions = {a.dest for a in _parser(operation)._actions}
        if "format" in actions:
            parameters["format"] = "json"
        if "max_output_bytes" in actions:
            parameters["max_output_bytes"] = budget
        value = execute(
            operation, parameters, root=root, project_id=project_id, data_root=data_root
        )
        from .worker_amendments import deliver_from_environment

        value = deliver_from_environment(value, project_id)
    text = render(value, format=format, max_output_bytes=budget)
    from .worker_amendments import reply_text

    if format == "brief" and isinstance(value, dict):
        prefix = reply_text(value)
        if prefix:
            text = prefix + text
            if len(text.encode()) > budget:
                text = text.encode()[:budget].decode("utf-8", "ignore")
    result = {
        "content": [{"type": "text", "text": text}],
        **(
            {"structuredContent": value}
            if format == "json"
            and len(json.dumps(value, ensure_ascii=False).encode()) < budget - 256
            else {}
        ),
    }
    supplied_parameters = original.get("parameters")
    token = (
        supplied_parameters.get("controller_token")
        if isinstance(supplied_parameters, dict)
        else None
    ) or os.environ.get("CONTINUITY_CONTROLLER_TOKEN")
    if token:
        from .secret_redaction import redact_secret

        result = redact_secret(result, token)
    try:
        from .usage_meter import record
        from .collaboration_registry import list_projects

        project_root = original.get("root")
        if not project_root and original.get("project_id"):
            project = next(
                (
                    p
                    for p in list_projects(original.get("data_root"))
                    if p["project_id"] == original["project_id"]
                ),
                None,
            )
            project_root = project["control_root"] if project else None
        if project_root:
            record(
                project_root,
                command="mcp:" + name,
                response_bytes=len(json.dumps(result, ensure_ascii=False).encode()),
                estimated_grep_bytes=0,
                data_root=original.get("data_root"),
                host="mcp",
            )
    except (OSError, ValueError):
        pass
    return result
