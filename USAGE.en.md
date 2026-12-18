# Usage

[中文](USAGE.md) · [README](README.en.md) · [Deployment](docs/deployment.en.md) · [Documentation](docs/README.en.md)

## Choose a path

| Goal | Start |
|---|---|
| Solo work that survives compaction | Initialization and continuation below |
| Member-local CLI/AI sharing private Issues/PRs | [Gitea mode](docs/gitea-collaboration.en.md) → [Repository/global configuration](docs/collaboration-storage.en.md), without a Continuity server |
| ClaudeA to ClaudeB controller replacement with plan and reporting habits | [Controller continuity](docs/controller-memory.en.md) |
| Dispatch workers, wait and read reports | [Two-worker example](docs/workflows.en.md#one-controller-and-two-workers) |
| A team or separate state host | [Team path](docs/workflows.en.md#a-team) and [SSH deployment](docs/deployment.en.md#separate-controller-and-state-hosts) |
| Existing MASTER/STATUS or explicit State claims | [Advanced State adoption](docs/state-workflows.en.md) |

## Install

Python 3.11+. Prefer an isolated environment:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install 'continuity-plane==0.1.0a55'
```

On Windows use `.venv\Scripts\python.exe` and `.venv\Scripts\continuity.exe`. Later examples assume `continuity` is on PATH. Global pipx installation, upgrades, offline wheels and rollback are in [deployment](docs/deployment.en.md).

## Initialize

Run in your repository:

```bash
continuity init --root . --project-id demo
continuity collaboration register --project-id demo --control-root . --repository-root .
continuity whoami --root . --assignee controller --controller controller
continuity collaboration packet --project-id demo --assignee controller
```

`init` creates project-local `.continuity/` with project.yaml, State SQLite and governance templates. `register` adds the project to the user collaboration registry. Do not reinitialize or overwrite existing plans; see State adoption first.

`whoami` reports this invocation's identity; it neither acquires a lease nor logs into a provider. For a persistent shell set `CONTINUITY_ASSIGNEE` and `CONTINUITY_CONTROLLER`. Give concurrent worker instances separate identities.

## Connect your agent

See [the starting guide](docs/agent-start.en.md) for four startup commands and a pasteable agent brief.

A working CLI does not prove hooks are enabled. Choose Codex, Claude Code or generic MCP in [deployment](docs/deployment.en.md), then inspect actual tools and event receipts. Keep native authentication and routing intact.

## Compaction and continuation

Save the small increment needed to continue:

```bash
continuity handoff write --project-id demo --plan 'Finish the current regression before the next item' --next-action 'Run the task tests'
continuity handoff show --project-id demo
continuity lesson add --project-id demo --lesson-id check-logs --text 'Inspect the failing check before diagnosing load' --source 'Current regression record'
```

Enabled hooks save a session return point before compaction and restore it through the host's supported event. Claude injects at SessionStart(compact); PostCompact only verifies. Without hooks this does not happen automatically. A deferred shared-handoff refresh is a warning, not proof that shared state is current.

Controller memory consists of reviewed reference notes injected at session start. It is separate from the State audit log, which stores append-only, revisioned events; memory notes do not carry State-level audit records.

## Collaboration

Cards are the work list; Todo can project them instead of becoming a second stale queue.

```bash
continuity todo from-cards --project-id demo
continuity collaboration task list --project-id demo --status dispatched --format brief
continuity collaboration changes --project-id demo --since 0
continuity collaboration wait --project-id demo --since 0 --event attempt.finished --event attempt.timeout --timeout-seconds 30
continuity worker events --project-id demo --since-cursor 0 --follow
continuity collaboration inbox wait --project-id demo --recipient controller --follow
continuity collaboration inbox unread --project-id demo --recipient controller --count
```

Persist `next_cursor` and continue pages while `truncated` is true. worker events streams started, progress, completed, failed, rate-limited and blocked facts from stream_cursor without a monitoring window; --all-projects uses project:cursor pairs. A wait or inbox-wait timeout is not a failed worker. Inbox wait is local observation, not a remote process wake-up. Send may omit message_id; acknowledgement supports one ID or bounded `--before/--all --limit` batches, then archive of acknowledged messages. See [workflows](docs/workflows.en.md) for dispatch, handback and evidence.

When work must wait for capacity or quota, enqueue with `continuity dispatch … --enqueue`, then run one `continuity worker queue run --watch` process. Use `worker queue status` for gates and `worker queue pause`/`resume` for the host switch. Transient 429/quota/gateway outcomes return with backoff and queue transitions enter the change feed. See `continuity help worker.queue.run`.

Final reports receive non-blocking writing-quality checks when saved (`continuity_report_final`, card `--report-file`, and worker job completion); structured warnings are recorded in card and report metadata and surfaced in `continuity report <task-id>`, MCP `continuity_worker_report`, `continuity board`, and `continuity web`, never blocking submission. Run `continuity report lint --file report.md` for a standalone check (`--format json`, `--task-id`, `--task-body-file`, `--project-id`). The five checks are `opening` (throat-clearing or bare topic statements on the first sentence after any leading headings), `filler` (word-bounded English and exact Chinese filler vocabulary), `evidence` (requires a test count, exit code, commit SHA, `file:line`, or unit-bearing measurement), `closing` (trailing recap section headings, recap lead-ins, or pleasantries), and `task-echo` (high paragraph overlap with the card body). Configure per project under `[report_writing]` in `continuity-checks.toml` on the integration ref: `enabled = false` disables all checks, `disabled = ["closing"]` mutes individual codes, `filler_words` / `extra_filler_words` replace or extend the vocabulary, and `task_echo_overlap` (default `0.8`) / `task_echo_min_tokens` (default `12`) tune restatement detection.

## Read less code

```bash
continuity context index --root .
continuity context lookup --root . --query YOUR_SYMBOL --format brief --max-output-bytes 1024
continuity context dependents --root . --query YOUR_HEADER --format brief
```

Replace the identifiers. Indexing uses current Git tracked files; follow a miss with narrow search. Dependents are indexed relations, not a complete compiler call graph. Legacy subcommands do not share every flag: inspect `--help` rather than adding unsupported packet budget options.

## Rules and primary sources

Make rules canonical; generate any script mirror and reference long policies by hash.

```bash
continuity rules export --project-id demo --audience worker --format text
continuity reference list --root .
continuity help reference.add
```

Record current standards and official OS/library documentation, sections read and adoption reasons. These are source declarations, not proof of correct implementation. Missing sources leave explicit unverified scope, not an invented “best” implementation.

## Accounting and validation

```bash
continuity observe report --root .
continuity help
```

Response bytes, hook overhead, replacement estimates and host tokens/cache counters are separate. Negative estimates remain visible. Unknown pricing, capacity or provenance stays unknown. See [validation](docs/validation.en.md) for current capabilities and synthetic measurements.

## Storage

State, collaboration data, index caches and native sessions are different stores. Paths, data-root flags, environment variables and remote isolation are in [deployment](docs/deployment.en.md). Do not move an account directory to query it elsewhere or keep recoverable artifacts on volatile storage.

## Writing rules and copy cards

Enable the project writing rules with `continuity rules pack enable writing --project-id demo`; disable them with `continuity rules pack disable writing --project-id demo`. The two rules, `writing-reader-first` (prose) and `writing-interface-copy` (interface copy), travel through the normal worker rules context and are counted separately in `continuity rules usage`. The pack-level `domains` value is only a catalog label; rules with `class: always` are not filtered by domain. Pack-level `audience` selects the receiving role, currently `worker`.

The rule attachment carries the source notes. `continuity rules export --project-id demo --audience worker` lists each attachment's `sha256` and `read_command`; run `continuity rules attachment --project-id demo --sha256 <sha256>` to read it. The installed package includes the attachment, so enabling the pack is enough.

Mark a card as a copy task with `continuity collaboration task update --project-id demo --task-id card-123 --domain copy`. This replaces the card's domain list, so repeat `--domain` to keep other domains. The writing rules ask the worker to provide three concise, clear and precise versions of each copy item in `copy-options.<lang>.md`, recommend one and explain why. After the controller or owner chooses, write the selected wording to project vocabulary: `continuity memory add --scope project --project-id demo --entity-id button-save --alias Save --statement 'Save changes' --source copy-options --confidence confirmed`. Future workers can retrieve relevant vocabulary by task.

## Backup and removal

Back up project `.continuity/`, the collaboration data root and custom artifacts before removing software. State bundle export/import/rollback covers only its declared scope, not the entire collaboration registry or native accounts. See [State](docs/state-workflows.en.md).

## Releases and PyPI

Current package: `0.1.0a55`; Git tag: `v0.1.0-alpha.55`. [GitHub Releases](https://github.com/skyhua0224/continuity-plane/releases/latest) use the regular Release category. The alpha version still signals evolving compatibility; PyPI installation requires an exact pin or `--pre`.

[Changelog](CHANGELOG.en.md) · [Release policy](docs/releases.en.md)
