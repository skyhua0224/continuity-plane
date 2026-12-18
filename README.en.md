<div align="center">

# Continuity Plane

**A project record for AI coding agents to keep plans, assignments and progress across sessions and hand-offs.**

[![PyPI](https://img.shields.io/pypi/v/continuity-plane?include_prereleases)](https://pypi.org/project/continuity-plane/) [![Release](https://img.shields.io/github/v/release/skyhua0224/continuity-plane?include_prereleases)](https://github.com/skyhua0224/continuity-plane/releases/latest) [![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE) [![Managed with Continuity Plane](docs/assets/managed-with-continuity-plane.svg)](https://github.com/skyhua0224/continuity-plane)

[简体中文](README.md) | English

</div>

---

## What it is

When you work with AI coding agents such as Claude Code or Codex, the plan, the division of work and the progress live only in the chat. Once the chat is compacted, closed or handed to another agent, they are gone: a new session re-reads the code to guess where things stand, and agents you sent off cannot see what the others are doing.

Continuity is a local collaboration tool that gives agents a **project record separate from chat**: task cards, assignees, progress, reports and open decisions. Agents can read and write these records through MCP tools. Installed hooks that the host loads and trusts save or continue session information when the relevant lifecycle events occur.

By default, Continuity needs no external database service or background service. `continuity init` creates a project-local SQLite State file at `.continuity/state.sqlite3`.

Controller memory consists of reviewed reference notes injected at session start. It is separate from the State audit log, which stores append-only, revisioned events; memory notes do not carry State-level audit records.

## When it helps

| Situation | Without Continuity | With Continuity |
|---|---|---|
| The context was compacted, or you start a new session the next day | The plan stays in the old chat; the agent re-reads code to guess progress | Read the current task, next step, constraints and open decisions from the project record; enabled host hooks can continue a session on relevant events |
| One agent coordinates and assigns work to others | You write prompts, monitor processes and dig reports out of logs | The coordinator splits work into cards and dispatches them; completion is available through event records or a configured session-delivery path, and reports are attached to cards |
| Agents run sub-tasks in the background | Claude Code's native background sub-agents re-read their whole transcript with their own model every 30 seconds, just to update a status line | Workers dispatched by Continuity are separate processes without that cost |
| Another person or model takes over | Explain everything again | The handoff keeps the plan, assignments and open decisions |

## 📊 Measured: with and without

These results came from Claude Code sessions (Sonnet 5.5) in isolated directories; prompts did not mention Continuity. The original evaluation script is not in the public release, so the results cannot be reproduced from the release package alone.

**Taking over yesterday's work** (the previous session is gone; the new one must state each task's status, its owner and the open decision; 5 facts, 3 runs per arm)

| | Facts right (3 runs) | Tokens (median) |
|---|---|---:|
| Code and git history only | 1, 1, 1 | 77,640 |
| A PLAN.md written when the work started | 2, 4, 1 | 78,531 |
| **With Continuity** | **4, 4, 5** | **64,333** |

**Background sub-tasks** (Claude Code 2.1.312, one sub-task running about 2.5 minutes)

| | Extra "progress summary" model calls |
|---|---:|
| Native background sub-agent | 5 (one every 30 s, each with the sub-agent's full transcript) |
| **Worker dispatched by Continuity** | **0** |

**After compaction**: the resume packet is about 1.1 KB and states the current task, next step, constraints, open decisions and verification entry correctly (simulated session, 3 runs).

**Where lookup fits**: when finding 3 type definitions in an 807-file C++ repository, Claude's grep found all of them in one call with 37k tokens; Continuity's lookup also found all of them, but used 85k tokens because loading and querying the tool took extra turns. Grep is a better fit for a single known definition; Continuity lookup helps when grep returns too many matches or when you need symbol references across a large repository.

Improvements between versions are in each version's [release notes](docs/releases.en.md).

## ✨ Highlights

- **Task cards and to-dos** — split "fix A, test B, then document it" into cards for different agents or people; each card states the goal, the files it may touch and how it is checked, and to-do lists are generated from the cards
- **Dispatch and supervise agents** — one tool call sends a card to Codex, Claude or the Antigravity CLI in the background; Continuity records start, heartbeats, exit reason, runtime environment and final report, attaches the report to the card and fetches the executor's commits into the project repository; concurrency is managed per channel and quota per account
- **Track execution results** — worker start, progress and end events are stored durably and can be read by the coordinator. Session delivery requires a configured target and a running relay; see the [owner notification channel](docs/commands.en.md#owner-notification-channel). The optional Telegram panel shows status, accepts answers and sends alerts; notifications can also go to configured channels
- **Continue after compaction or a new session** — installed hooks that the host loads and trusts save or continue session information when the relevant lifecycle events occur; a handoff can carry the plan, open decisions and approval sources to a new coordinator
- **Narrow code lookup** — a local code index returns a few locations for a symbol, path or reverse dependency, definitions first, about 1 KB by default; grep is usually a better fit for a single known definition
- **Shared rules and sources** — rules, terminology, reference documents and lessons are kept apart, and dispatch context can include relevant rules; the MCP server also includes usage guidance and separate typed tools for common operations
- **Usage you can see** — `continuity observe adoption` counts how each agent session reached Continuity, through MCP or the CLI, and which operations still go through the shell

<details>
<summary><strong>Cards, to-dos and handoffs</strong></summary>

- Card fields: title, body, objective, next action, exit criteria, assignee, lane, priority, allowed files, worktree, branch, commit, verification and final report
- Statuses: queued, dispatched, active, blocked, ready-for-review, completed, merged, rejected and superseded
- Dependencies: `--dependency` names prerequisite cards; `task list --dependencies-ready` lists only cards that can start
- To-dos: `todo from-cards` projects cards into a list per assignee, or a multi-part instruction can be compiled into a personal to-do list
- Handoffs: `handoff write` stores the plan, next action and open decisions; `handoff show` puts open decisions, blocked cards and failed jobs first. Reviewed controller memory injected at session start is reference material, separate from the append-only, revisioned State audit log; memory notes do not carry State-level audit records
- Shared backend: optionally use private Gitea Issues/PRs as the task source, with each member on their own CLI and MCP

</details>

<details>
<summary><strong>Dispatch, queues and quotas</strong></summary>

- Workers: Codex, Claude Code or any custom command; Continuity never stores or copies logins
- Preview before dispatch: the assembled prompt, rules, code pointers and checks, then start
- Supervision: heartbeats, idle time, timeouts, exit code, actual working directory and Git HEAD; leftovers from a crash or reboot can be listed and cleared
- Queue: work waits when capacity or quota is short, and one runner starts it in order; transient 429 and quota errors back off and retry
- Fallback: a project fallback only starts after the same model's transient retries are used up; authentication failures and content-policy refusals never switch channels automatically
- Resume: `worker resume` continues the native session, returning to the original thread once quota resets

</details>

<details>
<summary><strong>Hooks and MCP</strong></summary>

- Hooks: `SessionStart`, `PreCompact`, `PostCompact`, `UserPromptSubmit`, `PostToolUse`, `Stop` and `SessionEnd`; `SubagentStart`/`SubagentStop` on Claude Code and `PreToolUse` on Codex
- MCP: the `continuity` server provides cards, dispatch, waiting, reports, handoffs and code lookup
- Remote: the coordinating machine and the state host can differ, with hooks and commands forwarded over SSH
- Metering: returned bytes, hook injections, host tokens and cache counts are kept apart; adoption counts store numbers, never conversation text

</details>

## 🧭 How it works

```mermaid
flowchart LR
    U[You] -->|a request| C[Coordinator agent]
    C -->|continuity_task_add| K[(Task cards)]
    C -->|continuity_worker_dispatch| W1[Worker A]
    C -->|continuity_worker_dispatch| W2[Worker B]
    W1 -->|continuity_report_final| K
    W2 -->|continuity_report_final| K
    K -->|end notice + next tool| C
    C -->|continuity_handoff_write| H[(Handoff)]
    H -->|continued when enabled host hooks run| C
```

A typical run:

1. You give the coordinator a request. It splits it into cards with `continuity_task_add`, each saying what to do and how to check it.
2. `continuity_worker_dispatch` previews the dispatch; `launch=true` starts the worker in the background.
3. The coordinator waits with `continuity_events_wait` and reads events. Session delivery of an end notice also requires a configured target and a running relay.
4. The worker finishes with `continuity_report_final`: report, commits and checks go onto the card, the card becomes ready for review, and the coordinator is told.
5. The coordinator reads the report and arranges review or merge. Before the context fills up it calls `continuity_handoff_write`; enabled host hooks can continue work in a later session according to the host contract.

## 🚀 Quick start

Requires Python 3.11+ and Git.

```bash
pipx install 'continuity-plane==0.1.0a55'
continuity --version
cd your-repo
continuity collaboration register --project-id demo --control-root . --repository-root .
```

Then install the plugin for your agent (next section) and describe the work, for example "assign these three tasks to two agents and record the handoff requirements." You can also create a task card manually:

```bash
continuity collaboration task add --project-id demo --task-id first-card --lane-id main --mode patch --priority p1 --title 'Create an example task card' --objective 'Verify the task-card workflow' --next-action 'View the task card' --exit-criterion 'The task card appears in the list' --body 'Record the work to perform'
continuity collaboration task list --project-id demo --format brief
```

Existing installs, venvs, Windows paths, upgrades and rollback: [deployment guide](docs/deployment.en.md).

## 🤖 Connect your agent

| Host | Install | What you get |
|---|---|---|
| Claude Code | `continuity-plane` plugin | Collaboration skill, all hooks, and the `continuity` MCP server |
| Codex | Codex plugin `continuity-plane-state` | Card, dispatch, waiting, report and code lookup MCP tools plus the collaboration skill |
| Codex | Codex plugin `continuity-plane-search` | The code lookup MCP tool alone; not needed with `continuity-plane-state` |
| Codex | Codex plugin `continuity-plane` | Session and compaction hooks |
| Antigravity CLI | `continuity-plane` plugin installed by `continuity agy install` | Collaboration skill, lifecycle hooks and the `continuity` MCP server |
| Other stdio MCP clients | Add `continuity-mcp` | The same MCP tools |

```bash
claude plugin marketplace add skyhua0224/continuity-plane
claude plugin install continuity-plane@continuity-plane --scope user
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.55
codex plugin add continuity-plane-state@continuity-plane
codex plugin add continuity-plane@continuity-plane
continuity agy install --scope global
```

After an upgrade, reconnect MCP or start a new session so the host loads the new tools. In Codex, trust the new hook definitions under `/hooks`.

The MCP tools you will see most:

| When | Tool |
|---|---|
| Session start, after compaction, on a new assignment | `continuity_start` |
| Split, change or look at work | `continuity_task_add` · `continuity_task_update` · `continuity_task_list` · `continuity_task_show` |
| Send to a worker and wait | `continuity_worker_dispatch` → `continuity_events_wait` → `continuity_worker_report` |
| Worker reporting | `continuity_progress` · `continuity_report_final` · `continuity_review_request` |
| Handoff | `continuity_handoff_write` · `continuity_handoff_show` |
| Find code | `continuity_context_lookup` |
| Everything else (rules, sources, quota, queue, batches) | `continuity_plan(action=…)`, parameters from `continuity_help` |

Every command, parameter and hook: [command and tool reference](docs/commands.en.md).

## 📚 Documentation

| To | Read |
|---|---|
| Install, upgrade, plugins, several machines | [Deployment](docs/deployment.en.md) |
| Work alone, coordinate workers, work as a team | [Usage](USAGE.en.md) · [Workflows by role](docs/workflows.en.md) |
| Opening and closing conventions for agents | [Agent start](docs/agent-start.en.md) |
| Every command, parameter and hook | [Command and tool reference](docs/commands.en.md) |
| Restore plans and habits when the coordinator changes | [Controller continuity](docs/controller-memory.en.md) |
| Typical scenarios | [Use cases](docs/use-cases.en.md) |
| Progress on project views and graphical products | [Project views](docs/project-views.en.md) · [Visual products](docs/visual-products.en.md) |
| What is verified and what is not | [Validation matrix](docs/validation.en.md) |
| Version history | [Changelog](CHANGELOG.en.md) · [Releases](https://github.com/skyhua0224/continuity-plane/releases) |

## ⚠️ Known limits

- Cards record intent and facts; they never grant merge, push, deploy, paid-model or account access.
- `allowed-file` and the repository write guard prevent mistakes; they are not a security sandbox.
- Only workers dispatched through Continuity have full run records; a host's own sub-agents record start and stop only.
- Events are stored durably and can be read through the event interface. Session delivery requires a configured target and a running relay; without them, no session delivery occurs.
- The native Windows CLI and hook entry point are verified on Windows 11; Claude Code sessions on Windows, real multi-account quota and long two-machine waits still lack field verification; see the [validation matrix](docs/validation.en.md).

## 🐛 Feedback

When you open an [issue](https://github.com/skyhua0224/continuity-plane/issues), include `continuity --version`, the host (Claude Code/Codex and version), redacted commands and output, and steps to reproduce. Do not upload raw sessions, secrets or private project material.

## 📄 License

[Apache-2.0](LICENSE); attribution requirements in [NOTICE](NOTICE).
