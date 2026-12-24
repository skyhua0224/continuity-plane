# Command and Tool Reference

[中文](commands.md) · [Project home](../README.en.md) · [Docs index](README.en.md)

This page lists Continuity commands, MCP tools and hooks by feature, for looking up parameters and limits. New users should start with the [project home](../README.en.md) and [usage guide](../USAGE.en.md). `continuity help <operation>` is the authority for each command's parameters.

<a id="start"></a>
## Install and try one useful action

Python 3.11+ is required; code indexing also needs Git. A pipx installation makes the CLI available to host integrations:

```bash
pipx install 'continuity-plane==0.1.0a56'
continuity --version
# Register inside your repository; replace demo with its stable project ID
continuity collaboration register --project-id demo --control-root . --repository-root .
continuity whoami --root . --assignee controller --controller controller
```

See [deployment](deployment.en.md) for existing installations, venvs, Windows and pipx/uv upgrades. The host process must find the CLI on PATH; with a venv, use absolute executable paths in MCP configuration.

`continuity self-update [--dry-run] [--force]` upgrades this install with its own tool (pipx, uv or a virtual environment). It exits 0 when updated or already current, 1 on a failed lookup or upgrade, 2 when it refuses an editable, source, system-interpreter or private install, and 3 when it defers because worker jobs run on this host (`--force` overrides). `continuity doctor` reports `versions` (CLI, MCP launcher, plugins, skew). See [Update notices](deployment.en.md#update-notices-and-continuity-self-update).

Registration is enough for the Todo and collaboration examples below. Use `continuity init --root . --project-id demo` when you also want project-local .continuity files, governance templates and authoritative State; do not initialize over an existing directory. whoami declares this invocation's identity, not a controller lease. Give concurrent executors stable, distinct identities rather than transient MCP connection IDs.

<a id="todo"></a>
## Todo

**Personal checklist:** compile explicit work into a durable queue, inspect its items and record results as work finishes.

```bash
# A single agent's execution checklist
continuity todo compile --project-id demo --session-id controller --prompt 'Fix parser boundaries; add regression tests; summarize verification'
continuity todo list --project-id demo --format brief
continuity todo complete --project-id demo --item-id ITEM_ID --result 'Completed this item and retained verification'
```

Copy `ITEM_ID` from the list output. Use `activate --item-id … --reason …` to switch an item explicitly, `block --item-id … --reason …` to record a blocker, and `link` to associate an item with an existing task card. Complete any open item by ID; completion order does not need to match the original order.

**Existing task cards:** Use Todo as a live view of those task cards instead of maintaining a duplicate plan:

```bash
continuity todo from-cards --project-id demo --assignee worker-a
continuity todo list --project-id demo --format brief
```

The view follows task-card status and defaults to open states. Repeat `--status` or use `--all` to change the selection. In brief output, `execution_state` separates queued, assigned, running, blocked and review: a task card assigned to a worker but not dispatched is assigned; only a live execution binding is running. Blocked rows include a bounded reason. Legacy queue contents remain as history. Task-card activation uses `--assignee` or `CONTINUITY_ASSIGNEE`; `session-id` is only a continuation label. See `continuity help todo.compile` and `continuity help todo.from-cards` for parameters.

<a id="collaboration"></a>
## collaboration

### Create, assign and update task cards

A task card stores instructions, objective, next action, acceptance criteria, assignee, lane and priority. Optional fields cover worktree, allowed files, branch, commits, verification and reports. Create one in the registered demo project:

```bash
# The controller assigns a focused card to an independent executor instance
continuity collaboration task add --project-id demo --task-id parser-fix --lane-id parser --mode patch --priority p1 \
  --title 'Fix parser boundaries' --objective 'Limit changes to the parser and regression tests' \
  --next-action 'Locate symbols and reproduce boundary input' --exit-criterion 'Reproducible regression and explicit unverified scope' \
  --assignee worker-a --allowed-file src/parser.py --allowed-file tests/ \
  --body 'Check existing parser constraints, add a regression, fix it, and preserve commands, results and out-of-scope findings.'
continuity collaboration task list --project-id demo --assignee worker-a --status queued --format brief
continuity collaboration packet --project-id demo --assignee worker-a
```

The packet gives the assigned main task card and bounded collaboration entry points; `task show` expands its instructions. Prompt assembly combines the rules and task-card content. For manual execution, claim and update the task card:

```bash
continuity collaboration task claim --project-id demo --task-id parser-fix --assignee worker-a
continuity collaboration task update --project-id demo --task-id parser-fix --body 'Add the confirmed scope and test entry point'
continuity collaboration task show --project-id demo --task-id parser-fix --include-report --format brief
```

Body-only updates preserve status. Moving to queued preserves the assignee; only explicit `--unassign` clears it. The active controller-lease holder may reassign a task card with a recorded `--reason`; using another identity is not required. States include queued, dispatched, active, blocked, ready-for-review, completed, merged, rejected and superseded; local completion is separate from acceptance. Filter lists by status, assignee, lane, query, update time and result count. `--all` includes closed cards; `--full` expands fields. `task show` defaults to 64 KiB; larger lists continue from `next_cursor`. Priorities are p0, p1 and p2, and lanes separate parallel work. Allowed-file declarations are not an OS sandbox.

### Project goal / 项目目标

Each project may keep one overall goal and ordered milestones. Goal writes require the declared `owner` identity or the active controller-lease holder. Progress is calculated from task card status, with closed cards excluded from the denominator:

```bash
continuity goal set --project-id demo --actor owner --title 'Ship a reliable parser' --success-criterion 'Regression tests pass'
continuity goal milestone add --project-id demo --actor owner --milestone-id parser --title 'Parser' --status active
continuity collaboration task update --project-id demo --task-id parser-fix --milestone parser
continuity goal progress --project-id demo --format brief
continuity goal show --project-id demo --format json
```

`goal import-master --file MASTER.md --dry-run` previews the first H1 and milestones under a goal section. Add `--apply --project-id demo --actor owner` to write the structured goal. Writes accept `--expected-revision` and reject conflicts.

Alpha35 retains the [private Gitea Issue / PR backend](gitea-collaboration.en.md): members use their own local CLI / MCP and tea login for shared tasks, claims, accepted handoffs and real PR review requests, without a Continuity server. Issues own task state; local snapshots are caches. Conflicts are explicit; claims are not strong cross-machine locks. The [storage/configuration contract](collaboration-storage.en.md) separates committed declarations from member-local data. Local-card examples below are a separate mode.

### Close, reopen, archive and bulk-manage cards

Closing a task card records its reason, actor, timestamp and previous status. `close --kind stale|duplicate|obsolete` changes the status to superseded, while `--kind wont-do` changes it to rejected. Stop a running task card with `continuity worker stop` first. `reopen` restores a superseded or rejected task card to queued and retains its close history. `archive` previews by default. With `--apply`, it appends ended task cards and their details to a monthly JSONL archive while retaining an index that keeps them readable by ID. `task show` and `task list --archived` read archived task cards.

```bash
continuity task close --project-id demo --task-id old-card --kind stale --reason 'Expired' --actor owner
continuity task reopen --project-id demo --task-id old-card --reason 'Requirement returned' --actor owner
continuity task archive --project-id demo --ended-before 30d --apply --actor owner
continuity task bulk-close --project-id demo --status queued --query 'parser' --kind obsolete --reason 'Scope cancelled' --apply --actor owner
continuity task list --project-id demo --archived --query parser
```

Bulk close and archive show a preview before execution and record a batch ID when applied. An archived card with completed, merged or superseded status still satisfies dependencies.

For SSH, zsh or any shell where quoting a long body is error-prone, put the updates in JSON:

```bash
continuity collaboration task update --project-id demo --batch updates.json
cat updates.json | continuity collaboration task update --project-id demo --batch -
```

Updates run sequentially, at most 50 per file, and stop at the first failure with completion/failure indexes. The batch is not an all-or-none transaction. Shared Gitea mode still requires `operation_id` and `expected_remote_revision` per item.

`--dependency ID` (repeatable) expresses prerequisite cards in both local and Gitea modes; completed, merged and superseded are terminal. `task list --dependencies-ready` returns only cards satisfying that rule. Claim, activation and dispatch reject unmet dependencies. A legacy “Depends on:” sentence is surfaced as a migration hint and never silently inferred as a dependency. Local and Gitea list calls now share one envelope: `items`, `total_items`, `next_cursor`, `has_more`.

Every `task list --format json` row carries `priority`, `milestone_id`, `created_at` and `updated_at`; MCP `continuity_task_list` uses the same fields. `task update --clear-commit` (MCP `clear_commit` or `commit: ""`) clears a stale commit and records a `task.commit-cleared` event, after which the card can be dispatched again. Review-mode cards, and cards whose recorded jobs all report `usage.files_changed == 0`, start a new attempt without `--fresh`; cards with real changes keep the existing `--fresh`, `worker resume` or `worker handoff` protection.

`task add` requires a non-empty `--body`/`--body-file`; without one the card could never be dispatched. On the local backend `task update --body` (and `--title`, `--objective`, `--priority`, `--exit-criterion`) revises a card at any time: each changed body gets a revision number and a sha256, both recorded in the change log, and a dispatch stores the body sha256 and revision in its job. A dependency may be declared before it is complete: `task add --assignee X --dependency Y` creates the card as `queued` and claim, activation and dispatch refuse it until Y is completed, merged or superseded. `--mode review` is a valid mode; a rejected mode, priority or status lists the valid values. A rejected length names the field, its size in bytes and the limit (`next_action` takes up to 4096 bytes). `task update --dry-run` validates an update and prints the resulting card (`dry_run: true`) without writing it; it is not available for shared Gitea tasks. Reassigning without `--actor` fails with JSON that has `missing_argument: "--actor"`; the card is left unchanged. MCP `continuity_task_add` accepts `exit_criterion` as one string or a list, and `body_file` (a path on the state host) instead of `body`.

Per-card model limits: `task add/update --min-tier strong|standard|light --deny-model NAME` (repeatable; `task update --clear-model-constraints` removes them). Dispatch, the queue, handoff and fallback refuse a model below the tier or in the deny list and name the allowed models. Operators label an adapter with `worker configure --model NAME ... --tier strong`; unlabeled adapters use a built-in family default (opus, sol, grok strong; sonnet, astra, glm standard; luna, haiku light; anything else standard). Fallback candidates that a card forbids are skipped.

Cards declare the runtime a worker needs: `task add/update --requires normal-sched --requires netns` (repeatable, replaces the list; `--requires-policy warn|reject` sets what an unmet need does for that card, otherwise the project policy applies; `task update --clear-requires` removes them). Valid names: `normal-sched` (scheduler policy other than SCHED_IDLE), `netns` (can create a network namespace, `unshare -rn true` succeeds) and `cap-net-admin` (CAP_NET_ADMIN in the effective set); an unknown name is refused with the full list. Dispatch, resume, handoff and queue launches sample the dispatching process itself before the worker starts (the worker inherits its scheduler class, nice value, credentials and cgroup): everything met starts as usual; an unmet need produces an explicit warning by default — a multi-line stderr message naming the requirement, what was observed, the likely causes (ananicy demoting by process name, the launching session already idle, unprivileged user namespaces disabled) and the fixes (correct the ananicy rule and relaunch from a clean unit with `systemd-run --user`, `chrt`/`renice` with CAP_SYS_NICE, or run on a host that has the capability) — plus change-feed event `dispatch.runtime-env-warning`, and the job records `runtime_requirements` and `launch_runtime_env`. With card `--requires-policy reject` or project `context-set --worker-requirements-policy reject` the dispatch is refused: structured error `failed_gate=runtime_requirements` with the same explanation and three ways forward (relax the card policy, relax the project policy, or pass `--ignore-runtime-requirements` for this launch), event `dispatch.runtime-env-refused`; `--dry-run` reports the refusal the same way without writing the event. A forced start with `--ignore-runtime-requirements` is recorded as `action=ignored` with event `dispatch.runtime-env-override`. Fields that cannot be sampled (other platforms, a process that already exited) are recorded as unknown and only noted; a requirement whose field is unknown is noted the same way. The project default is `warn`; `context-show` reports `worker_requirements_guard`.

The worker kill guard is off by default. `task add/update --worker-kill-guard on|off|inherit` sets one card and `context-set --worker-kill-guard on|off|inherit` the project (the card wins); when neither says, `CONTINUITY_WORKER_KILL_GUARD=on` in the dispatcher's environment does. A guarded Linux worker can signal only processes it started, and `sudo` and other privileged helpers stop working.

Projects can optionally put each background worker job in its own transient systemd user scope with memory limits: `continuity collaboration context-set --project-id demo --integration-root /srv/repo --worker-memory-max 4G --worker-memory-swap-max 8G`; optionally add `--worker-memory-high 3G` as the soft limit. The `worker_memory_scope` field in the `context-set` result and in `continuity collaboration context-show` shows the current limits (`enabled` is `false` when unset). Values accept bytes, uppercase `K/M/G/T` suffixes, or `infinity`; `0` is accepted only for `MemorySwapMax`. The feature is off unless configured. When `systemd-run` or the systemd user manager is unavailable (including macOS, Windows, containers and plain SSH sessions), Continuity keeps today's launch path and records the fallback reason without refusing dispatch. Job records include configured limits, scope unit and launch mode; OOM kills of any process in the scope are classified as `cgroup-oom`, not a provider-configuration failure.

### Board (TUI)

Review and manage each project's goal, milestones and cards in the terminal:

```bash
pipx inject continuity-plane textual   # or pip install 'continuity-plane[tui]'
continuity board                       # remote state host: ssh -t HOST continuity board
```

`continuity board` requires stdin, stdout and stderr to be terminals; use `continuity web`, `continuity status`, or `continuity owner panel` in non-interactive environments.

The left column lists projects; the middle shows the goal, milestone progress and task cards; the right shows the selected card's details (report headings, verification stamp, gate gaps, review state and changed checks). Actions run as `owner` through the same checks as the CLI:

| Key | Action | Key | Action |
|---|---|---|---|
| `1` `2` `3` `4` `0` | open / review / queued / blocked / all | `/` | search ID or title |
| `a` | accept (complete) | `c` | close (kind and reason) |
| `o` | reopen | `p` | cycle priority |
| `m` | attach to a milestone | `f` | filter by milestone |
| `x` | archive an ended card | `B` | bulk close: preview the count, then confirm |
| `g` | set the project goal | `M` | add a milestone |
| `r` | refresh | `q` | quit |

`owner` is a declared identity, not authentication. Anyone who can run commands on the state host can use this identity, with the same access as editing the state files.

### Web board (read-only)

Watch projects, running workers (liveness, silent duration, auto-resume wait), card details (safe Markdown report rendering, verification gaps, amendments) and the live change journal (Server-Sent Events with automatic polling fallback) in a browser using only the Python standard library and packaged static assets:

```bash
continuity web                                                # binds 127.0.0.1:8765 by default
continuity web --open                                         # start and open in the default browser
continuity web --host 0.0.0.0 --port 8765 --public-url http://10.0.0.2:8765 --allow-cidr 10.0.0.0/24
continuity web pair --project-id <id>                        # print a one-time code that lets a browser write
continuity web service install --host 127.0.0.1 --port 8765   # install and restart login service (systemd unit continuity-web)
continuity web service status
continuity web service uninstall
```

Deep links use hash routing: `<url>/#/projects/<id>` opens a project and `<url>/#/projects/<id>/cards/<task>` opens a card directly. On startup the server atomically writes `<data_root>/web/server.json` (`url`, `pid`, `pid_identity`, `started_at`) and removes it on clean shutdown; `web_server_info.current_url(data_root)` returns the URL only when that process is still alive with the same identity. The event feed filters by kind (including `board.post`), card and model.

**Job timeline and usage:** `<url>/#/projects/<id>/jobs/<job>` opens one job's timeline (from the "Timeline" link in the worker roster or from a card's recent jobs). The header shows the outcome, total duration, tokens (total, input/output, cache hit ratio), turns, tool calls (with failures), the model and behaviour warnings. Below it a waterfall lists queueing, worker start, each attempt, automatic-resume waits, background waits, fetch-back, commit identity, dispatcher verification and the controller wake, with bars on one shared scale for steps whose times were recorded. Model turns and tool calls come from `output.jsonl`; its rows carry no timestamps, so they are listed in order and marked "unrecorded" rather than given invented times, and a step with only an upper bound (verification, for example) is drawn hatched and labelled "≤". Every step expands to its details, and the output is bounded (the first and last tool calls, plus a count of the rest). Each job in the worker roster also gets a usage line (total tokens, cache hit ratio, turns, tool calls/failed) and a behaviour warning badge; a running job is read incrementally from the end of its output and marked live. The JSON is `GET /api/projects/<id>/jobs/<job>/timeline`: `{schema_version, project_id, job_id, task_id, job, origin, span_ms, steps[{sequence, stage, started_at, offset_ms, duration_ms, data}], usage, behaviour, bounds}`; usage fields use the OpenTelemetry gen_ai names (`gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens`), every field is chosen by name, and no token or prompt text is included.

**Web console and writes:** The console is at `<url>/`; the classic board is at `<url>/board/`. Browsing is read-only. In a terminal on the Continuity host, `continuity web pair --project-id <id>` (repeatable) generates a pairing code; agents, scripts and other non-terminal callers must provide the controller token. The project needs an online controller. The code is valid for 5 minutes, works once and can be issued at most 5 times per minute. A paired browser receives a 15-minute `HttpOnly; SameSite=Strict` session that renews while in use, for up to 12 hours. Run `continuity web pair revoke --project-id <id>` to revoke it immediately. Available writes are adding instructions, following up, adding/editing/completing/removing a todo, and answering or skipping a question. Each write is prepared with a preview and then committed. A change to the target, controller lease or session causes rejection. Repeated submissions return the first result. Actions are recorded in `<data_root>/web/action-audit.jsonl`. A follow-up does not start or resume a job.

**Security model:** apart from the pairing, session and write endpoints above, any method other than `GET` or `HEAD` receives `405 Method Not Allowed`. Write endpoints check the same token and networks and refuse cross-origin requests. Every JSON/SSE response is built from an explicit field whitelist so secrets such as `controller_token` in `job.json` are never served; the page escapes all content and only turns `http(s)` links into `rel="noopener noreferrer"` anchors. Binding defaults to `127.0.0.1`. Binding any non-loopback address requires an access token (generated with `0600` permissions at `<data_root>/web/token` when `--token-file` is omitted) and prints the one-time `/?token=` login URL once; visiting it sets an `HttpOnly; SameSite=Lax` cookie and redirects to strip the query parameter, and every subsequent request checks `Authorization: Bearer`, `X-Continuity-Token` or that cookie. Requests from loopback and repeatable `--allow-cidr` networks require no token so shared deep links carry no secret; requests from other addresses still require the token.

**Board link at the end of replies:** while `continuity web` runs (it records its address and process in `<data_root>/web/server.json`), MCP calls with which a controller changes Continuity state (add, update and close cards, launched dispatches and handoffs, writing `continuity_plan` actions) return a `board_link`: a deep link to the project or card, with an instruction to end the reply to the user with it. Read-only calls, previews and worker calls get none, and nothing is added while the board is not running. The link uses the `--public-url` address; with `--allow-cidr` covering the usual networks it needs no token. Where the status panel opens in the conversation, set `"reply_link": false` in `owner-panel-settings.json` in the data directory to leave the link out.

**Status page in the chat:** in clients that support MCP Apps, the MCP tool `continuity_status_panel` (`project_id` optional, all projects by default) opens a page with open questions, stuck and running tasks, work finished today, and quota. You can answer questions on the page. The model receives only a summary of at most 2 KB. See [Status page in the chat](mcp-app-status-panel.en.md).

### Inbox, incremental changes and waiting

Inbox messages have durable IDs and explicit acknowledgement. They do not guarantee a wake-up in every host. `send` may omit `--message-id`; Continuity generates and returns the final ID. An explicit ID remains an idempotency key. `ack` supports one ID, a time cutoff, or `--all` with a bound, followed by archive of acknowledged messages.

```bash
continuity collaboration inbox send --project-id demo --sender worker-a --recipient controller --message-id parser-note-1 --task-id parser-fix --body 'Please confirm the compatibility requirement'
continuity collaboration inbox list --project-id demo --recipient controller
continuity collaboration inbox ack --project-id demo --recipient controller --message-id parser-note-1
continuity collaboration inbox ack --project-id demo --recipient controller --before 2026-10-20T00:00:00Z --limit 1000
continuity collaboration inbox ack --project-id demo --recipient controller --all --limit 1000
continuity collaboration inbox archive --project-id demo --recipient controller --limit 1000
continuity collaboration inbox unread --project-id demo --recipient controller --count
continuity collaboration inbox wait --project-id demo --recipient controller --follow
```

Use changes for “what happened while I was away?” and wait to block on worker events instead of rereading the ledger or polling processes:

```bash
# Zero is the first cursor; subsequently use the returned next_cursor
continuity collaboration changes --project-id demo --since 0 --max-output-bytes 2048
continuity collaboration wait --project-id demo --since 0 --event attempt.finished --event attempt.timeout --event dispatch.policy-stopped --timeout-seconds 30
```

If truncated, keep reading from next_cursor. Jumping to high-water skips undelivered events. Multiple event filters match any listed event; a wait timeout is not worker failure. `collaboration drift` checks stale/contradictory records; collaboration doctor reports ledger writer versions. inbox wait observes new messages by default (use --include-unread to start from existing unread); --follow has no deadline, and reconnecting scripts use stream_cursor.

### Shared worker board

Parallel workers usually cannot talk to each other. Cards dispatched together for one goal can carry the same batch label; board posts are stored append-only per project and arrive in another worker's reply on its next call to any Continuity MCP tool.

```bash
# Batch label: cards in one batch see each other; omit it to use the card's
# milestone, and when neither exists the card has no batch
continuity worker dispatch --project-id demo --task-id parser-fix --model primary --batch parser-goal --background
continuity collaboration task update --project-id demo --task-id parser-fix --batch parser-goal

# Post: delivered to the batch, or to a named card or assignee; --task-id is the author's card
continuity board post --project-id demo --task-id parser-fix --text 'parse() now takes an options object; update callers'
continuity board post --project-id demo --to parser-fix --text 'the README example needs the options object'

# Read: page by batch; --ack advances the controller read cursor
continuity board read --project-id demo --batch parser-goal
continuity board read --project-id demo --since 12 --ack
```

Delivery targets only other jobs in the same batch or addressed (`--to`) to a card or assignee, and never echoes the author's own job. One tool reply carries at most five posts and 4 KB in total; the rest arrive on the next reply. A post with neither a batch nor a recipient is readable with `board read` and is not pushed. Each post is at most 2 KB and each project keeps the newest 200; every post records a `board.post` change event. Worker identity comes from the environment (`CONTINUITY_TASK_ID`, `CONTINUITY_JOB_ID`, `CONTINUITY_ASSIGNEE`); the controller and owner post with `--actor`. `worker report` lists the posts its job sent and received, and the controller start packet shows unread counts per active batch. Over MCP, use the `board.post` and `board.read` actions of `continuity_plan`; no new tool is added.

<a id="worker"></a>
## Worker: dispatch, supervision, resume and reports

The prompt a dispatched worker receives opens its task part with the card id and job id and says that it is the only worker on the card, that no other executor is assigned and that it does the card's work itself; a creator, the dispatcher (`dispatcher`), earlier executors or model handoffs are labelled as history or routing. This text follows the task separator, so the stable prefix shared across cards does not change.

Configure an already authorized native client or custom adapter on the execution host. Replace YOUR_MODEL_ID, worktree and verification requirements with real values; adapter configuration does not authenticate a provider.

```bash
continuity worker configure --model primary --provider codex --provider-model YOUR_MODEL_ID
continuity collaboration prompt --project-id demo --task-id parser-fix --assignee worker-a
# Preview does not launch a model; start only after checking the plan
continuity dispatch --project-id demo --task-id parser-fix --model primary --effort high --dry-run
continuity dispatch --project-id demo --task-id parser-fix --model primary --effort high --background --timeout-seconds 86400 --idle-timeout-seconds 5400
continuity report parser-fix --project-id demo
continuity worker events --project-id demo --since-cursor 0 --follow
continuity worker events --all-projects --since-cursor 'demo:120,other:80' --follow
continuity worker events --project-id demo --since 120 --consumer controller --wait 30
continuity worker wait --project-id demo --task-id parser-fix --timeout-seconds 3600
continuity worker report --task-id parser-fix --project-id demo --offset 2048
continuity worker jobs --project-id demo --status ended
continuity collaboration reconcile --project-id demo --format brief
```

Claude, Antigravity and custom adapters are also supported; adapters that share one quota pool can declare `--account NAME` (an opaque local label, never credentials), and adapters can declare `--channel NAME` for per-channel concurrency gates (`--channel ''` clears an explicit label back to automatic derivation). When `--channel` is omitted, Continuity derives the channel from `provider` / `profile_provider` plus `provider_model`: `zai/*` or `glm*` → `glm`, `*deepseek*` → `deepseek`, `xai/*` or `*grok*` → `grok`, `gemini*` → `gemini`, Claude on `antigravity` → `agclaude`, native `claude` → `claude`, `*gpt*` / `openai/*` / `sol` / `terra` / `astra` → `gpt`, and anything else → `other`. Dispatch assembles complete rules, the card body, attachment references and bounded code routes. It retains run IDs, logs, native session references and reports. Create the card first, or let `--title/--body` create it at dispatch; a card without a worktree gets one at dispatch (below). After background dispatch, wait for that task's end event before reading its report. For running jobs, `worker jobs` shows the supervisor and model process ids, whether each is alive (`alive`/`gone`, checked against the process start time so a reused pid does not count; `remote` on another host), the seconds since the last output, and whether the job is waiting to auto-resume, so liveness does not need the logs; it also reports `waiting_for_workers` (total running and queued jobs dispatched for the project) so a controller does not report a stage finished while work is still live.

Stall sweep: the owner channel sweeps running jobs about once a minute on the state host; `continuity worker sweep` runs the same sweep by hand or from cron. A job whose supervisor is gone is recorded `lost` and wakes the controller. A job whose processes are alive but which has written nothing for 30 minutes (`--silent-minutes`), or which has waited more than 30 minutes to auto-resume (`--long-wait-minutes`), wakes the controller once and records a `job.stalled` event that the owner channel also alerts on. A job that has run for an hour without reporting a single model event (for example only connection warnings: the agent may never have started), or with ten or more capacity or rate-limit reconnects, is reported once, with a suggestion to hand it off: those reconnect lines keep its output fresh while it barely moves. The job itself is left running; its own no-output timeout still decides when it ends. When the controller stops a job that had been reporting capacity or rate-limit errors, that signal is kept and shown by `quota report` (source `stopped-job`).

Model families: Continuity reads a family (gpt, glm, gemini, claude, deepseek, grok, other) from the model an adapter actually calls, so adapters with different names are recognised. A card can limit itself to some families with `--only-family` (repeatable), a hard limit. Cards in the `ui` domain prefer gemini and claude: automatic model choice and automatic fallbacks keep to them when one is available, and an explicitly named model from another family still runs with a `model_preference_warning` in the dispatch result.

Commit identity: worker commits always carry the project's commit identity, by default `user.name`/`user.email` of the project checkout, or set with `continuity identity set --project-id P --value "Name <email>"` (`identity show` prints it); other identities of the same person, such as a GitHub noreply address, are registered with `identity alias --value "Name <email>"` and their commits are kept as they are. Local adapters receive it through `GIT_AUTHOR_*`/`GIT_COMMITTER_*`; a wrapper that runs the agent on another host or account can forward `{git_author_name}` and `{git_author_email}` from its command. For every adapter, before fetching a job's commits back, Continuity checks the commits the job made on the card branch. The committer decides: a commit with a foreign committer is re-created with the same tree, message and dates under the project identity, and its author changes only when it is that same foreign identity, so a cherry-picked or rebased commit keeps its author. A commit any other branch, remote-tracking branch or tag already has (a collaborator's work that was pulled in) is never changed. The card branch moves only when nothing else moved it and the range has no merges; the result records it as `commit_identity`. `continuity identity audit --project-id P` lists commits with another identity and the branches that contain them; it only explains the fix and never rewrites a shared branch.

### One-step dispatch and worktrees

```bash
# Create the card, its worktree, and start the worker in one call
# (MCP: continuity_worker_dispatch with title, body, launch=true)
continuity worker dispatch --project-id demo --task-id parser-fix --model primary --background \
  --title "Handle empty parser input" --body "Return an empty list on empty input; add a test; report what changed and how it was checked"
# Only the worktree (for a card or a branch)
continuity worktree create --project-id demo --task parser-fix
continuity worktree create --project-id demo --branch spike/cache --base main
continuity worktree recipe --project-id demo
```

When a card has no worktree, dispatch creates one before starting the worker. The branch is the card's `branch` (or the card ID), started from the integration branch; if that branch is already checked out in another worktree, that worktree is reused. The directory is `<project checkout>.wt/<card id>`. A preview (`--dry-run`) only reports the path it would create. Resume and handoff never create one; they continue in the worktree that holds the earlier work. `--no-create-worktree` restores the refusal with commands.

Declare what a fresh worktree needs in `continuity-worktree.toml` at the repository root. The file is read from the integration branch, so a worker's edit in its own checkout has no effect, and it is a guarded path:

```toml
[worktree]
base = "main"                                  # start point for new branches (optional)
copy = ["node_modules", "apps/*/node_modules"] # copied from the project checkout (shares blocks on btrfs/xfs)
link = [".env.local"]                          # symlinked
setup = ["pnpm install --offline --frozen-lockfile"]
timeout_seconds = 1200
```

`setup` commands run in order inside the new worktree, without a shell, and stop at the first failure. On failure the worktree is kept and dispatch refuses with `failed_gate=worktree_setup` and the output tail. The refusal below applies to an existing worktree that does not qualify, and to `--no-create-worktree`.

Dispatch (including the `--dry-run` preview, resume, handoff and queue launches) accepts only an isolated Git worktree by default, because a worker switches branches. It refuses a card without a worktree, a card whose worktree shares `git rev-parse --show-toplevel` with the project's own checkout (a registered control or repository root, or the context integration root), or a directory that is not a linked worktree (the main working tree of another clone, a non-Git directory or a missing path), and no worker starts. The refusal is the structured error `failed_gate=worktree_required` with a `reason`, an executable `git worktree add ...` command and the `task update` command that points the card at the new worktree; when the card branch is already checked out in a linked worktree it names that path instead. A project that does not need this isolation opts out under the controller lease with `collaboration context-set --worker-checkout-policy any-checkout`; the default is `isolated-worktree`, and `context-show` reports the current policy.

Use Continuity's persistent queue when a request should wait instead of starting immediately; external filler scripts are unnecessary:

```bash
continuity dispatch --project-id demo --task-id parser-fix --model primary --enqueue --request-id parser-fix-a --priority 10
continuity worker queue run --project-id demo --watch --controller controller --controller-token-file ~/.config/continuity/demo.lease
continuity worker queue status --project-id demo
continuity worker queue pause --reason 'maintenance'
continuity worker queue resume
```

One runner can hold the non-blocking single-instance lock for a project/data root. It reuses normal dispatch validation for cards, controller lease, client/channel/model capacity and observed quota/cooldown. MCP safely exposes `worker.queue.enqueue/status/pause/resume/cancel/requeue`; `worker.queue.run`, which starts provider processes, remains CLI-only. Capacity or quota gates leave requests queued waiting for a slot; transient 429/quota/gateway outcomes return with backoff. Enqueue, waiting, blocked, retry and launch transitions enter the change feed for `changes`/`wait` and hooks. `pause` is a host switch and does not kill workers already running. `worker queue enqueue` and `status` report `runner.consuming`; when no runner holds the lock they say so and give the start command (`continuity worker queue run --project-id P --watch`). See `continuity help worker.queue.run`.

### Rotate a queue lease

The CLI uses `--controller-token-file PATH`, then an explicit legacy argument, then `CONTINUITY_CONTROLLER_TOKEN`. Without an explicit token, `controller acquire` generates a new one instead of reusing the environment. Use a nonempty regular file you own (mode `0600`, no symlink); a final newline is fine. A bad file stops the command. The legacy warning appears only when stderr is a terminal. Watch runners read credentials only at startup. With legacy arguments they re-execute once under the same PID to remove the inline token, but it can still be visible briefly at startup.

Upgrade the state host first, then the clients. New SSH clients send the token on standard input; old state hosts reject these requests.

1. On the original host, use the same account, project and data root throughout. Replace `demo` and `controller` below. Record request IDs with `continuity worker queue status --project-id demo --format json`. Wait for launches to finish and disable automatic restarts until ready. Verify that `runner.pid` belongs to this project's old runner on this host. Substitute that number for `PID` in `kill -TERM PID` (background jobs may ignore Ctrl+C). Confirm `runner.consuming` is false. Do not delete or re-enqueue requests. `pause` affects the whole host.
2. For migration alone, put the current lease from your private store in `~/.config/continuity/demo.lease` and skip to step 3. If it appeared in process arguments, rotate it. With the old lease in that file, run the following in a private Bash shell. Stop on error; if acquisition fails, keep both files and check the holder before retrying. Renewal alone does not rotate the token.

```bash
(
  set -e
  umask 077
  lease="$HOME/.config/continuity/demo.lease"
  next=$(mktemp "$lease.XXXXXX")
  python3 -c 'import secrets; print(secrets.token_hex(16))' > "$next"
  continuity controller release --project-id demo --owner controller --controller-token-file "$lease"
  continuity controller acquire --project-id demo --owner controller --ttl-seconds 10800 --controller-token-file "$next"
  mv "$next" "$lease"
) >/dev/null
```

3. Update the MCP server, renewer and service configuration to use the new credential. Start exactly one runner with the `worker queue run` command above, or restart the updated service instead. Recheck queue status in another terminal: `runner.consuming` should be true and pending IDs still present or launched. Renew before expiry.

worker events emits newline-delimited started, progress, completed, failed, rate-limited and blocked facts from cursors rather than a monitoring time window. A single-project cursor is an integer; --all-projects uses project:cursor pairs and every row carries stream_cursor.

Use `--since CURSOR`, `--wait SECONDS`, and an optional `--consumer NAME` when one batch of status changes must survive a waiter restart. This mode returns one JSON object with `events`, `next_cursor`, and `timed_out`. Events contain status changes only, with `job_id`, `task_id`, `model`, `old_status`, `new_status`, `failure_class`, `time`, and `cursor`; heartbeats are skipped. The consumer cursor is written atomically under the data root only after the batch is delivered. Killing a waiter leaves undelivered events available to the next invocation with the same consumer name. Without `--since`, a read starts at the present; a consumer registers its starting point before its first wait and then continues from its acknowledged cursor, so a waiter killed during its first wait loses nothing. Pass `--since 0` to read the history; `--since head` starts at the present and returns the current cursor at once. An explicit cursor beyond the newest event is refused (`failed_gate=cursor_ahead`, with the current head in the error) instead of being echoed back so a monitor never waits forever; a saved consumer cursor beyond the newest event (a replaced change log) continues from the head and reports `cursor_reset`. A batch larger than `--max-output-bytes` returns the events that fit, marks `truncated: true` and stops `next_cursor` after the last one, so the next read continues. A wait timeout is a normal empty result and exits 0.

Worker events say what really happened. An in-job retry (a transient failure the same job resumes or restarts after a backoff) is `attempt.retrying` with kind `retrying`: it is not terminal, raises no "ended" notice and never wakes `worker wait`. A job ends exactly once, with `job.completed`, `job.failed`, `job.interrupted` (killed, signalled, timed out) or `job.lost`, each carrying `status`, `reason`, `failure_class` and `job_id`; the existing `attempt.finished` is still written for the same terminal outcome (additive, so older consumers keep working) and carries `job_id`, which makes `worker wait` and hook notices act on the `job.*` event only, once per outcome. Older `attempt.finished` rows without `job_id` still count as terminal. Kinds are `started`, `progress`, `retrying`, `retry-scheduled`, `completed`, `failed`, `interrupted`, `timeout`, `rate-limited`, `blocked` and `lost`, plus `warning` for runtime-environment notices (see below); `worker wait` wakes only on the terminal kinds `completed`, `failed`, `interrupted`, `timeout`, `rate-limited`, `blocked` and `lost`.

worker wait blocks outside the model: for the given `--task-id` (repeatable), or any task in `--project-id` / `--all-projects`, it exits at the first terminal event (completed, failed, interrupted, timeout, rate-limited, blocked, or a finished with unknown status). It starts at the current tail and never replays history; pass the `stream_cursor` of the last line to `--since-cursor` when restarting so events between two waits are not missed. Each event is one compact JSON line (project_id, task_id, kind, reason / failure_class and `next`, the MCP call to make). After `--max-events` events (default 1) it exits 0; on `--timeout-seconds` (0 = no limit) it prints one `status: timeout` line and exits 3. Output is flushed and no TTY is needed, so a host can run it as a background task and wake the model only when the process exits. This avoids looping `continuity_events_wait`, which waits at most 50 seconds and makes the model re-read its whole context on every return.

worker report now returns a summary page by default: the first 2 KB of the report, its markdown headings with character offsets for `--offset`, the total size and `next_offset_chars`. `--offset N` reads a page from that position (bounded by `--max-output-bytes`); `--full` returns everything when it fits the budget. The MCP `continuity_worker_report` uses the same default.

`worker report` states whether it is final. The header carries `final=true|false` and `job_status=` (the card's latest job: `completed`, `failed`, `running`, `interrupted`, `lost`, or `none` when the card has no job). While the job is `running`, `dispatched`, `interrupted` or `lost`, the output starts with a line `INTERIM report: job … ` so a partial report is never read as the outcome; the MCP `continuity_worker_report` adds `final` and `job_status` fields. `worker jobs` shows `lost` jobs: a `running` job whose runner and worker processes are gone (pid plus recorded start identity; a recycled pid counts as gone) and whose newest start or heartbeat is older than twice the 10 s heartbeat interval is recorded as `lost` (event `job.lost`, reason `process-lost`), its attempt is closed as interrupted, the card is blocked like any interrupted attempt, and its dispatch reservation is released, so it no longer holds client capacity. `worker jobs` and `worker dispatch` apply this check; `worker jobs --status running` never lists a lost job, and `--status lost` or `--status ended` does. Jobs on another host are never judged lost, and an in-job retry waiting out its backoff keeps its runner alive, so it stays running.

When a job ends, Continuity streams the job's output once (`output.jsonl`, including its in-place retries and resumes) and stores its usage on `result.json`, `job.json` and the job index: tokens by kind (input, cached input, cache write, output, reasoning), cache hit ratio, turns, tool calls (total and failed), commands, files changed, retries and auto-resumes, wall and active seconds. Codex usage is summed over `turn.completed.usage`; Claude stream-json takes `result.usage` (the per-message sum only when the result row is missing); agy's `result.usage` is cumulative per conversation, so the last report of each is taken. Codex counts cached input inside `input_tokens` while Claude and agy report it beside it, so compare `prompt_tokens` (all input) and `total_tokens`; a failed turn reports no usage and is never counted as zero. Each `worker jobs` row and `worker report` show one line (`usage: in=… cached=… …`) and the controller wake message carries a short form; a job whose adapter reported none shows `tokens=unreported`, and a log cut at 16 MB `partial=true`.

The same read yields behaviour warnings, which never change the job's result: a `## Behaviour` section is appended to the job's own report file, `worker report` lists it before the report text, and a `task.diagnostics` event is journaled. `behaviour/repeated-failure`: the same command failed at least 3 times back to back with the same output. `behaviour/untested-change`: a completed job changed code or config and after the last change ran neither a test or check command (the project's registered verify/check commands and common runners such as pytest, `python -m unittest`, npm/pnpm/yarn test, cargo test, go test, dotnet test, ctest and make test, including behind ssh, flock, timeout or `bash -c`) nor a changed script; a build alone or a documents-only change does not count. `behaviour/tool-loop`: at least 5 identical tool calls in a row, each returning the same result. A status poll whose output changes and a wait that sleeps are not loops.

The same read records what the worker opened, as `reads` next to `usage` on `result.json`, `job.json`, the job index and the job history: the files its commands opened or searched (`cat`, `less`, `more`, `nl`, `head`, `tail`, `sed` without `-i`, `awk`, `rg`/`grep` with explicit file paths, `git show REF:path`, `git cat-file -p REF:path`), named as the repository names them, i.e. against the job's worktree and the project's registered roots, a relative path being the repository's own; the Continuity MCP calls by tool, a `continuity_plan` call by its action; the skills loaded (agy's `read_file` and Claude's `Read` of a `SKILL.md`, Claude's `Skill` tool, or a command that reads one; Codex exec JSON has no skill event, so for it a skill shows only when a command reads it); the policy attachments read by digest; and the rule ids the packet delivered, recorded at dispatch as `rules_delivered` (an older job is read from its prompt's rule markers). At most 60 paths, 64 tools, 32 skills and 128 rule ids are kept per job, documents first; what does not fit is counted. A path in a commit message, a redirection, a here-document body or a test run is not a read.

When a worker finishes through `continuity_report_final` (MCP) or `collaboration task update --report-file` with `--commit`, and when a job ends, Continuity fetches the card branch and the commits named in the report or the card `commit` field back into the project authority repository (the registered `repository_root`), writing `refs/continuity/<task>/<job>`. When the card branch can fast-forward it also advances `refs/heads/<branch>`; it never overwrites, and it explains in the report, when the branch cannot fast-forward, is checked out in any worktree, or the authority repository has an in-progress rebase/merge. A linked worktree sharing the object store needs no fetch and is verified directly. The fetch-back uses only local `git fetch`: it never pushes, never touches the working tree and never moves a checked-out branch. Success means `git cat-file -e <sha>^{commit}` succeeds in the authority repository; failures are written into the report notes and recorded as a `worker.commits-fetch-failed` event without blocking the report.

Cards with `mode=review` validate a structured JSON verdict block on `report_final` (and `task update --status ready-for-review --report-file`): `{"verdict": "accept"|"changes-needed"|"reject", "findings": [{"severity": "...", "file": "...", "line": 1, "summary": "..."}], "not_verified": ["..."]}`. An invalid or missing block asks the worker to fix it (at most 2 corrections), and a third invalid submission blocks the card with the validation reason. `task show` and the boards (`continuity board` and `continuity web`) render the verdict, findings and `not_verified`.

`continuity collaboration reconcile --project-id P [--root DIR] [--integration-ref REF] [--stale-days 3] [--format brief]` compares cards with git and jobs and is read-only by default. It suggests `merged` for cards whose recorded commit is an ancestor of the integration ref (default `refs/heads/main` of the project's integration root), `ready-to-merge` for `ready-for-review` cards whose review card (lane `review`, naming the card) is completed with an accept verdict, and `stale` for `active` cards with no running job and no update for `--stale-days` days. Each suggestion carries the command that applies it, one line each in `--format brief`. `--apply --actor A [--reason TEXT] [--task-id T …]` records only the `merged` suggestions (status `merged`, `landed_commit`, and a `task.reconciled` event with the actor and reason); merging a ready card and judging a stale one stay explicit `task update` commands.

Supervisor records attempt starts, heartbeats, no-output duration, completion reasons, exit codes and timeouts. After spawn it samples PID identity, actual cwd and Git HEAD. A clean exit alone does not promote a card: only an explicit `report_final`, `review_request` or `task update --status ready-for-review` by the current executor during that attempt submits it for review; existing ready-for-review/completed states are preserved. A successful exit without submission leaves the card `active` (`dispatched` becomes `active`), clears its blocker and sets `exit_without_submit` with a controller-action `next_action`; the owner panel keeps it under running work and shows the controller marker. Failures/interruption remain blocked. Stale attempts cannot overwrite newer runs, and the controller wake still fires. job.json and worker-jobs.json persist running/terminal status and exit_code, so completion is no longer inferred only from result.json.

Every job also records what the worker actually ran under. Daemons such as ananicy change the scheduling class of a process after it starts, by name, and children inherit the class, nice value, credentials and cgroup, so a worker started from an ssh session can spend its whole run in SCHED_IDLE unnoticed and its benchmarks or netem results are void. The supervisor samples the worker process right after it starts, again every 5 seconds (before each heartbeat) and uses the last sample at the end: scheduler policy (`os.sched_getscheduler`), nice, ionice (when available), cgroup (`/proc/<pid>/cgroup`), the CAP_NET_ADMIN/CAP_SYS_ADMIN bits of CapEff, whether a network namespace can be created (`unshare -rn true`, probed from the dispatching process whose credentials the worker inherits) and CPU affinity. Samples go into `job.json` (`runtime_env`, `runtime_env_samples`, `runtime_env_check`), `result.json`, the `attempt.started`/`attempt.finished`/`job.*` events and the bounded job history; a sample that differs from the previous one writes `attempt.runtime-env-changed`, and a post-start sample that finds a declared need unmet writes `attempt.runtime-env-unmet` once (kind `warning`, `reason` lists the requirements). Each `worker jobs` row carries `runtime_env`, `runtime_env_status` (the post-start check: met/unmet/unknown) and `runtime_requirements`; `worker report` adds two lines after its header: `runtime_env sched=… nice=… ionice=… netns=… cap_net_admin=… cpus=… cgroup=…`, plus `runtime_requirements requires=… preflight=<status>/<action> after_start=<status> [unmet=…]` when the card declares any. `worker events` classifies `dispatch.runtime-env-refused` as `blocked` and warnings, overrides and post-start changes/unmet needs as the kind `warning`; `worker wait` still wakes only on terminal outcomes. On other platforms fields that cannot be sampled are recorded as unknown without an error; a failed probe never fails the worker and is recorded as `runtime_sampling_error` in the result. `--ignore-runtime-requirements` is persisted with `dispatch --enqueue` and applies when the queue runner launches.

```bash
continuity collaboration task update --project-id demo --task-id parser-fix --requires normal-sched --requires netns --requires-policy reject
continuity collaboration context-set --project-id demo --integration-root /srv/repo --worker-requirements-policy warn
continuity dispatch --project-id demo --task-id parser-fix --model primary --background --ignore-runtime-requirements
continuity worker jobs --project-id demo --status ended
```

Dispatch and resume use a derived safety index: one sequential backfill after upgrade, then only appended change-log bytes. A damaged index or replaced journal rebuilds from authoritative JSONL. There is no need to delete history, and a missing index never bypasses a refusal gate.

After a host crash or reboot, run `continuity controller reservations --project-id demo --state stale` to inspect leftover job IDs. With the controller lease, `controller reconcile-host --apply --reason …` clears only reservations proven stale by host/boot or host-identity changes. Stale reservations no longer count against capacity.

Without channel or model caps configured, capacity behaves exactly as before: outer client-family caps (such as `codex=5`) apply per project + host + profile + client family. When multiple channels share one native client (such as GPT, GLM, DeepSeek and Grok under `codex`, or Gemini and Antigravity Claude under `antigravity`), set `channel:NAME=N` (shorthand `--channel-limit NAME=N`) and per-model sub-caps `model:NAME=N` (shorthand `--model-limit NAME=N`) on either the project lease (`controller acquire/renew`) or host-wide (`controller host-capacity`), while keeping the outer client-family cap as an outer ceiling. Channel and model live counts span all registered projects on the current host; setting a limit to `0` pauses new dispatches on that channel or model (`0/0` full), and `controller host-capacity --remove-limit KEY` removes a host limit. Dispatch refusals report current `live/limit`, per-project counts and executable next steps; queued requests remain `queued` waiting for a slot. `controller status` and `worker jobs` (including `--format brief` and MCP `continuity_worker_jobs`) display `live/limit` per channel and model alongside per-account pauses (`account_pauses`) and reset times.

To migrate from an external `channel-limits.conf` (`gpt=5`, `model.sol=3`, `glm=3`, `deepseek=3`, `grok=1`, `gemini=3`, `agclaude=2`) to native capacity gates, apply host-wide limits once (or pass them on a project lease):

```bash
continuity worker configure --model deepseek --provider codex --provider-model deepseek/deepseek-chat --channel deepseek
continuity controller host-capacity --project-id demo --owner controller \
  --host-client-limit codex=14 \
  --channel-limit gpt=5 --model-limit sol=3 \
  --channel-limit glm=3 --channel-limit deepseek=3 \
  --channel-limit grok=1 --channel-limit gemini=3 --channel-limit agclaude=2
continuity controller host-capacity --project-id demo --owner controller --channel-limit glm=3 --remove-limit model:sol
continuity controller acquire --project-id demo --owner controller --ttl-seconds 10800 \
  --client-limit codex=14 --channel-limit gpt=5 --model-limit sol=3
continuity controller status --project-id demo --format brief
continuity worker jobs --project-id demo --status running --format brief
```

Note: `controller host-capacity` and lease limits are operator declarations enforced against local reservations under the current data root, not remote provider quota queries.

```bash
continuity worker resume --project-id demo --task-id parser-fix --continuation 'Continue saved progress; check existing verification first' --background
```

Use **worker resume** for executors; top-level resume belongs to advanced State recovery. Native continuation needs adapter support and session references on the owning host/profile. Never move account/thread directories to another host to resume there. Effort passes through subject to adapter support. New attempts default to 24-hour total and 90-minute idle budgets, both overridable. A usage limit is quota exhaustion, not a content-policy refusal. Adapters configured with `--account` pause every adapter on that account (unlabeled adapters pause `origin/model`, and existing per-model records remain compatible). When the provider error or official-subscription snapshot supplies a future reset, the pause lifts automatically on the first read or dispatch at or after reset and writes a `dispatch.health-resumed` event with the reason; after reset Continuity prefers the recorded thread. Without a usable reset, dispatch stays paused until reconciled with `dispatch-health clear` (`--account` or `--model`). Legacy jobs with recoverable evidence receive a recorded correction rather than a manual JSON edit.

Before a resume starts, Continuity checks for empty rounds. Every dispatched job records the worktree HEAD, the numbers and evidence-file references in the card report and the number of verification records at that moment; a round (one ended attempt of the card) is empty when, between its own start and the start of the next attempt (or now, for the latest one), the HEAD gained no commits, the card gained no verification record and the report named no number or evidence file it had not named before (git object ids, dates and timestamps are not numbers). When the last two ended attempts are both empty, `worker resume` refuses to start with the structured error `failed_gate=empty_rounds`; the message lists each round's commits, verification records, new numbers and new evidence files as its basis and points at a handoff or a forced resume, and the refusal enters the change feed as `dispatch.resume-refused`. To run one more attempt deliberately, pass `--force --force-reason '…'`; the reason is recorded as `dispatch.resume-forced`, and every resume needs its own reason. `--dry-run` reports the refusal too without writing an event; uncommitted changes are not progress; attempts dispatched before the upgrade have no start snapshot and are not judged.

A running worker can take new requirements from the controller. `worker amend` appends a numbered, timestamped amendment to the card details (up to the latest 16, each at most 1000 characters) and records a `task.amended` change:

```bash
continuity worker amend --project-id demo --task-id parser-fix --text 'Keep the old fields in the JSON response' --actor lead
```

When a job is running for the card, the amendment is marked pending. On the worker's next call to any Continuity MCP tool (for example `continuity_progress`), the reply's top-level `amendments` carries it with a line asking the worker to read and apply it before continuing, and it is then recorded as delivered to that job. With no running job, the command says so and prints the `worker resume` command that would carry the amendment; resume continuations include undelivered amendments automatically. `worker report` and `task show` list amendments with their delivery state.

A short provider rate limit (429, "rate limit", no long reset) first resumes the same session with a bounded backoff (3 resumes, base 10 s, capped at 30 s per wait and 120 s in total; `--rate-limit-retries N`, `--rate-limit-backoff-seconds S`, `0` disables). Only a quota exhaustion, a reset longer than that budget, or repeated failures move on to a fallback model, and the event reads `fallback from X (rate-limit) -> Y`. A session that has no recorded thread yet cannot be resumed and falls back at once.

A job without fallback models no longer just fails when those short resumes are used up and it hits a rate limit, a capacity error, or a quota that resets within 6 hours (`quota-exhausted` with `available_at`). The supervisor waits for the provider's retry-after or reset (otherwise an exponential backoff from 60 s, at most 15 minutes per wait) and then resumes the same session with a short continuation prompt. It does so at most 3 times by default (`--auto-resume-attempts N`, `0` disables) and within the job's `--timeout-seconds`, counted from the first attempt. Each automatic resume is recorded in the result's `auto_resume` list (`attempt`, `reason`, `waited_seconds`, `at`, `resume_at`) and journaled as `attempt.retry-scheduled` with `mode=auto-resume` and a `message` such as "waiting for rate-limit; resuming the same session at …". While it waits, `auto_resume_waiting` in `worker jobs` and the `auto_resume waiting` line of `worker report` give the reason and the resume time, and the card's blocked reason names the resume time. `worker stop` still ends a waiting job. A reset beyond 6 hours, a used-up count or the job timeout ends the job as before, with the reason in `auto_resume_stopped`.

When a job fails, `error_excerpt` on its result is the provider's last error: the innermost human-readable message from Codex JSONL `error` / `turn.failed` events, a Claude error result, an agy ERROR result or a diagnostic line the adapter printed, reduced to one line of about 600 bytes at most, for example `Provider error 400: gpt-x requires Responses for tool calls; this account only supports Chat Completions`. It also appears in `worker jobs`, in `worker report` (the `last_error` line), in the card's blocked reason, on the `job.*` events and in the controller wake message, so the raw output need not be opened. When the provider refuses the request with HTTP 400 `invalid_request_error`, "requires Responses", "only supports Chat Completions", an unknown, unavailable or unsupported model, an unsupported parameter or similar, `failure_class` is `provider-config`: not retried, not counted as an empty round and not `permanent`. Its `next_actions` offer two ways forward: fix the adapter (wire API or provider model) with `continuity worker configure`, or hand the card to another model with `worker handoff`. 401/403 stays `authentication`, and a rate-limit or capacity signal in the same output wins.

To change model, resume is refused by design; use a handoff:

```bash
continuity worker handoff --project-id demo --task-id parser-fix --to-model other --continuation 'Run the parser tests next' --dry-run
continuity worker handoff --project-id demo --task-id parser-fix --to-model other --continuation 'Run the parser tests next' --background
```

The new attempt (normal dispatch gates and controller lease; reassigns the card to `worker-<model>`) receives the worktree path, branch and HEAD, `git status --short` and the diffstat of uncommitted changes, an excerpt of the last report and your continuation. The change log records `dispatch.handoff` with `from_model`, `to_model` and `reason`. It does not carry the old model's private session. MCP: `continuity_worker_handoff` (previews unless `launch=true`; callable by name, listed with `CONTINUITY_MCP_TOOLSET=full`).

A handoff is refused while the previous attempt still runs. When a model is stuck (for example the provider keeps reporting that the model is at capacity and reconnecting), stop it first:

```bash
continuity worker stop --project-id demo --task-id parser-fix --reason 'model at capacity, no edits in two hours' --controller lead --controller-token-file ~/.config/continuity/demo.lease
```

`worker stop` needs the controller lease and a reason. It writes a stop request into the job directory; the job's supervisor sends SIGTERM to the executor's process group on its next poll and SIGKILL 10 seconds later if it is still running. The job ends with `failure_class=stopped`: never retried, not counted as an empty round, commits still fetched back, dispatcher verification skipped. The command waits up to 30 seconds (`--wait-seconds`) and returns `status=stopped` with the handoff command to run next; the change log records `worker.stop-requested`.

Two controller commands manage the dispatcher verification of an ended job. Both act on the current project only:

```bash
continuity worker verify --project-id demo --task-id parser-fix --controller lead --controller-token-file "$TOKEN_FILE"
continuity worker verify-stop --project-id demo --task-id parser-fix --controller lead --controller-token-file "$TOKEN_FILE" --reason 'this commit was superseded'
```

`worker verify` repeats the verification in the job's own worktree. The worktree must be clean, HEAD must equal the recorded commit and the task card must have no live reservation; otherwise the command refuses and gives the reason. It waits for the result, so run long verifications in the background and do not end them with a shell timeout: after a forced end, the next `worker verify` on the same host takes over once that process is gone. `worker verify-stop` ends the running verification and records it as `stopped`, never passed, keeping the failures already seen; stopped and held runs without a failure do not count as failing commits.

A host runs one verification suite at a time. When the job ahead makes no progress for a long time, the jobs behind it are recorded as not verified; repeat them later with `worker verify`. A job that left its worktree unchanged runs no verification only when that commit already has a finished pass. If the fetch-back from an execution host fails, the changes are shown as unknown, with the reason, and verification still runs.

### Verification gate: a change cannot loosen the checks that judge it

From Alpha52, a card moving to `completed` or `merged` passes a verification gate. Its rules live in `continuity-checks.toml` at the repository root and are read only from the integration ref (default `refs/heads/main`); a copy on the worker's branch is never read, so a change cannot loosen the rules it is judged by.

```toml
guarded = ["schemas/**"]      # extra guarded paths; tests/, CI workflows, AGENTS.md, CLAUDE.md are built in
unguarded = ["CLAUDE.md"]     # drop a built-in path (the rules file itself always stays guarded)

[[verify]]
name = "unit"
command = "python -m unittest discover -s tests -q"   # split with shlex, no shell
timeout_seconds = 900

[[checklist]]
id = "tmp-age-cleaning"
paths = ["**/*.sh"]           # files the diff changes
pattern = "/var/tmp"          # lines the diff adds; with both, both must match
check = "Long-lived files under /var/tmp are deleted after 30 days"
source = "2026-11-29 incident"
```

The gate checks three things, all bound to the card's current commit:

- **Did the work change guarded checks?** When a job ends, the dispatcher compares the integration ref with the worker's commit and records guarded files that were modified, deleted or renamed; new tests do not count. The controller accepts them with `continuity task update --task-id T --accept-check-changes "reason" --actor <controller> --controller-token-file ~/.config/continuity/demo.lease`.
- **Did the dispatcher verify the commit itself?** After the job ends and its commits are fetched back, the dispatcher runs the `verify` commands in the worker's checkout and records them as `dispatcher-observed`. The worker's own test claims are kept but do not satisfy the gate. `worker report` and `task show` print the stamp, for example `verification: 2/2 checks passed (dispatcher)`, or `running` while the commands run. Override the commands for one job with `continuity worker dispatch … --verify unit='python -m pytest -q'` (controller lease, repeatable). After three failed verifications at three different commits, another dispatch of the card is refused under enforce (`failed_gate=verify_failures`) until a person decides.
- **Does the review cover the current commit?** `continuity_review_request` records the reviewed commit and the diff base and puts the diff stat and the triggered checklist items (at most 10) in the review card. The review report starts with `Verdict: accept` or `Verdict: changes-needed`; when the card moves to a newer commit the review goes stale and `task show` says `review stale`.

Set the mode with `continuity collaboration context-set … --verification-gate observe|enforce|off`:

| Mode | Behaviour |
|---|---|
| `observe` (default) | records `completion_gate` (`would-refuse`) and a `task.verification-gate` event; the card completes |
| `enforce` | refuses while gaps remain (`failed_gate=verification_gate`); the controller can record `--unverified-reason "reason"`; an owner confirming from the channel counts as human acceptance |
| `off` | not evaluated |

Run observe for a while and look at what it would have refused before switching to enforce. Cards without a commit (research, decisions) have nothing to verify and are not gated.

A policy refusal is judged from the provider's own error events and plain diagnostic lines, never from tool output such as source code a worker just read. A provider message that states a reset time without a time zone (`... will reset at 2026-10-29 15:31:01`) is read in the host's local time, so the cooldown expires instead of staying open.

HTTP 401/403, Cloudflare/proxy interception pages and gateway diagnostics are not upgraded to content refusal merely because they contain generic "policy" text; only explicit model-safety markers yield `policy-review`. For a legacy false label, a controller may review the exact job and run `continuity worker clear-policy-review --task-id … --job-id job-… --actor … --reason …`, recording one auditable correction and permitting an explicit same-thread resume.

Existing launch scripts can use `collaboration run --task-id … --assignee … -- <command>` or supervisor run for command bookkeeping. `supervisor daemon` performs one owner-host liveness pass, not resident-service installation; it skips full-history replay when no attempt is running. Retries and a project fallback policy handle selected transient failures; authentication errors and policy refusals do not trigger automatic channel switching. `worker completion-hook` can launch a local argv asynchronously and record a receipt without blocking worker completion; it is not a remote wake-up. To wake the controller session when a job ends, including a T3 session on another machine, use `controller wake-relay setup` from [Controller Wake](#controller-wake).

When a worker ends its turn while background work it started is still running, the job is no longer recorded as completed. The evidence is an agy tool step that started and never finished in the stream, or a report whose closing lines say it is waiting for a build, test or task; processes left in the worker's session count only together with one of those (after a 3-second grace period for the executor's own helpers to exit), and otherwise are just listed in the result's `background_leftovers`. By default Continuity waits for those processes to exit (up to `max_wait_seconds`, within the job timeout) and then resumes the same session, telling the model which work finished and which is still running; a job resumes this way at most `max_resumes` times (default 2). When the resumes are used up, the policy is `nonterminal`, or the report only says it is "waiting for …" while nothing is observed running, the job ends as interrupted with `failure_class=waiting-on-background`, the card becomes blocked, the controller is woken, and the result carries a resume command. Processes detached with `setsid` or as daemons leave the session and are not seen.

```bash
continuity worker background-policy show --project-id demo
continuity worker background-policy set --project-id demo --mode resume --max-resumes 2 --max-wait-seconds 3600
continuity worker background-policy set --project-id demo --mode nonterminal   # never resume; leave it to the controller
continuity worker background-policy set --project-id demo --mode off           # previous behaviour
```

For an explicitly protected canonical repository, set `--worker-write-policy canonical-read-only` and one or more `--canonical-repository-root` values in collaboration context-set. A Continuity Git wrapper on worker PATH blocks ordinary push/update-ref/receive-pack writes into that repository. This prevents mistakes, not hostile bypass through absolute git paths, another program or a more privileged account. `--worker-checkout-policy isolated-worktree|any-checkout` sets what dispatch requires of the card worktree (see Worker above); the default is `isolated-worktree`.

### Antigravity CLI (agy)

`agy` is a native executor next to codex and claude: it uses the execution host's own `agy` sign-in, models and quota, with no other gateway. The worker runs in the card's worktree, and resume continues the same agy conversation.

```bash
continuity worker configure --model ag-flash --provider antigravity --provider-model gemini-3.8-flash --official-subscription
continuity dispatch --project-id demo --task-id parser-fix --model ag-flash --effort low --background
continuity quota refresh --project-id demo --provider antigravity --model ag-flash
continuity agy inspect --json
continuity agy install --dry-run
continuity agy install
continuity agy status
```

- Configuration checks `--provider-model` against `agy models`. Use a base ID (`gemini-3.8-flash`) or an ID with an effort suffix (`gemini-4-neon-high`), which then allows only that effort. Effort is low, medium, high or xhigh; `max` is sent as xhigh.
- `quota refresh` reads `agy -p /usage` and takes the window with the least remaining share for the model's group (and for a separately metered model). It reads three times and keeps the tightest, because `/usage` occasionally answers with older data. Adapters configured with `--official-subscription` check this record before dispatch.
- `agy inspect` reads the version, model list, current model and effort, settings, hooks, skills, custom agents, G1 credits and quota. These slash commands run locally without a model call.
- `agy install` installs the plugin in the current workspace by default. Use `--workspace DIR` to select the worker checkout or `--scope global` for an explicit shared install on the owning host. The legacy `agy mcp-install` registers just the main MCP server and remains available for MCP-only setups.

<a id="mcp"></a>
## MCP and plugins: direct agent access

The CLI implements the operations. **MCP exposes callable tools; plugins install MCP configuration, skills and/or hooks into a host.** Choose the components you need and do not manually register servers already supplied by a plugin.

MCP is a host-managed local stdio child. After a host reboot or kill, the Continuity state store cannot restart it by itself; use the CLI/SSH route until Codex or Claude opens a new MCP connection. `collaboration doctor` reports this lifecycle boundary.

| Integration | What it provides | Choose it when |
|---|---|---|
| Codex plugin continuity-plane | Session/compaction lifecycle hooks; no MCP registration | You want automatic recovery and notices |
| Codex plugin continuity-plane-search | continuity-search-mcp and its lookup tool | You only need bounded code retrieval; not needed with `continuity-plane-state` |
| Codex plugin continuity-plane-state | continuity-mcp: Todo/collaboration plus advanced State tools | The agent should manage cards, rules and handoffs; ordinary planning needs no State claim |
| Claude Code plugin continuity-plane | Collaboration skill, lifecycle hooks and the continuity MCP server | One plugin for planning, retrieval and lifecycle integration |
| Antigravity CLI plugin `continuity-plane` | Shared collaboration skill, lifecycle hooks and the continuity MCP server | One workspace plugin for planning, retrieval and recovery |
| Other stdio MCP clients | Connect the server below directly | You do not use a supported plugin marketplace |

### Install a plugin

Install the CLI first. On Codex CLI versions supporting these commands, choose the needed components:

```bash
# Hooks; planning, State and code lookup
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.56
codex plugin add continuity-plane@continuity-plane
codex plugin add continuity-plane-state@continuity-plane
```

For code lookup without the other tools, use `codex plugin add continuity-plane-search@continuity-plane` instead of `continuity-plane-state`.

The host plugin browser can select the same packages. Review /hooks and trust the current definitions; installation does not automatically grant hook trust. See the [official mechanism](https://developers.openai.com/plugins/build/plugins) and [deployment/repinning instructions](deployment.en.md).

Install Claude Code in the actual active profile:

```bash
claude plugin marketplace add skyhua0224/continuity-plane
claude plugin install continuity-plane@continuity-plane --scope user
claude plugin list
```

Configure and verify multiple profiles separately. Remote-state deployments use the [SSH bridge](deployment.en.md#separate-controller-and-state-hosts), without duplicate local plugin hooks. A CLI upgrade does not refresh plugin caches or already running MCP processes. Check the package, plugin and fresh MCP serverInfo.version; reconnect or start a new session as needed.

### Which MCP tools are available?

From Alpha36, everyday operations are separate typed tools. Their parameters are generated from the CLI definitions and they run through the same code and guards as the CLI. `project_id` and identity default to the environment (`CONTINUITY_PROJECT_ID`, `CONTINUITY_TASK_ID`, `CONTINUITY_ASSIGNEE`) or to the registered project containing the working directory; every result carries `next`, the call that usually follows.

A call without `project_id` uses, in order: `CONTINUITY_PROJECT_ID`; the client's workspace roots — when the client declares the `roots` capability in `initialize`, the server sends `roots/list` after `notifications/initialized` and after `notifications/roots/list_changed`, and the first `file://` root that belongs to a registered project becomes the default (so a remote server started as `ssh HOST continuity-mcp` finds the project too; the server never waits for the answer, a client that does not answer is skipped quietly, and an in-place upgrade keeps the default and asks again); the working directory; the only registered project. A directory resolves to an exactly registered root first, then to the deepest registered ancestor; a linked worktree resolves through the main checkout of its Git common dir or its bound control root. `continuity_plan` uses only the client-roots default.

`continuity_task_add` (and `continuity_plan(action='task.add')`) without `assignee` creates an unassigned `queued` card for every caller; the caller is no longer assigned implicitly and is still recorded as the creator. An explicit `assignee`, `task.claim` and `todo.activate` assign as before.

| Tool | When to use it | CLI equivalent |
|---|---|---|
| `continuity_start` | Session start, after compaction, on a new assignment: your cards, unread messages and recent changes in one call | `collaboration packet` + `inbox list` + `task show` |
| `continuity_task_add` | Split work into a card; `body` is required and says what to do, the scope and how to check it | `collaboration task add` |
| `continuity_task_update` | Status, next step, assignee, branch, commit or body changes | `collaboration task update` |
| `continuity_task_show` / `continuity_task_list` | Read one card / list cards by filter | `collaboration task show/list` |
| `continuity_handoff_write` / `continuity_handoff_show` | Write before stopping or compaction / read when taking over | `handoff write/show` |
| `continuity_worker_dispatch` | Send a card to a worker; previews by default, `launch=true` starts it in the background | `dispatch --dry-run` / `--background` |
| `continuity_worker_jobs` / `continuity_worker_report` | List runs / read a card's report | `worker jobs` / `worker report` |
| `continuity_events_wait` | Read worker status changes from a persistent cursor and wait up to 50 seconds. Use `since`, `wait`, `timeout_seconds`, and `consumer` to control the cursor and wait. Heartbeats are excluded | `worker events --since` / `--wait` / `--consumer` |
| `continuity_progress` | A worker records a milestone | `collaboration task update --next-action` |
| `continuity_report_final` | A worker finishes: report saved, checks recorded, card ready for review, dispatcher told | `task update --report-file --verification-json` + `inbox send` |
| `continuity_review_request` | Create a review card for a finished card: bound to its current commit and diff base, with the checklist items the diff triggers; one per commit (`force_new` opens another, `allow_no_commit` permits a card without a commit) | No direct equivalent; a `task add` review card is not bound to a commit |

The tools below have existed since Alpha35 and remain available:

| Tool | Purpose and examples |
|---|---|
| continuity_help | Discover actual parameters by topic: todo.compile, task.add, rules.export |
| continuity_plan | Select actions for Todo, cards, inbox, rules, references, handoffs, lessons, sessions, changes/wait, batches/decisions, usage and worker.prepare previews |
| continuity_collaboration / continuity_collaboration_packet | Bounded collaboration reads and the assigned task entry, without a State write binding |
| continuity_todo_compile, continuity_todo_list, continuity_todo_complete, continuity_todo_block, continuity_todo_link, continuity_todo_activate | Direct Todo tools; continuity_plan is the common alternative |
| continuity_inbox | Send, list, single/bulk acknowledge and archive persistent messages; generated send IDs and structured failed_gate errors |
| continuity_context_lookup | Bounded symbol/path lookup, brief by default; the lookup code loads on the first call. `continuity-search-mcp` offers this tool alone, and existing configurations keep working |
| continuity_resume, continuity_inspect | Bind an advanced State recovery entry or inspect it read-only |
| continuity_checkpoint, continuity_autorun | Create/verify checkpoints or continue the current Work from a verified entry |
| continuity_work_activate, continuity_work_complete, continuity_work_transition, continuity_claim_recover | State Work lifecycle and leases, retaining revision/authorization/validator gates |

For example, pass these arguments to continuity_plan; it shares the CLI todo from-cards contract:

```json
{"action":"todo.from-cards","project_id":"demo","format":"brief","parameters":{"assignee":"worker-a"}}
```

For continuity_context_lookup, root is absolute on the host containing the code:

```json
{"root":"/workspace/project","query":"parse_message","format":"brief","max_results":5,"max_output_bytes":1024}
```

Not every CLI command is an MCP execution tool. **Dispatch/worker resume, adapter configuration, supervisor and controller run currently use the CLI.** An agent may invoke them through its authorized shell; planning MCP itself does not start providers, merge Git or deploy.

Without plugins, add this connection configuration to your MCP client. It is host configuration, not a one-shot shell command:

```json
{
  "mcpServers": {
    "continuity": {"command":"continuity-mcp","args":[]}
  }
}
```

When state lives on another host, use `continuity-mcp --proxy ssh://HOST` as the host's MCP command: a local proxy caches the tool list and reconnects after drops, so SSH flaps no longer change the host's list. See [Deployment](deployment.en.md#stable-mcp-over-ssh).

<a id="hooks"></a>
## Hooks: what happens automatically?

| Event | Codex | Claude Code | Antigravity CLI | Continuity behavior |
|---|---|---|---|---|
| SessionStart | Supported | Supported | Injects recovery and update notices with `injectSteps` | Bounded recovery entry and meaningful changes, not mandatory full-history rereading |
| PreCompact | Supported | Supported | `Stop` saves a bounded turn checkpoint | Save next action, constraints, verification and controller scene; checkpoint State when configured |
| PostCompact | Verify/recover through the host-supported path | Verify; inject at SessionStart(compact) | Verifies at startup or the first invocation of a later turn | Deduplicate delivery for a recovery generation |
| UserPromptSubmit | Supported | Supported | `PreInvocation` checks for a new user turn | Bounded planning/intake/change guidance, without a second forced Todo for card workflows |
| PreToolUse | Supported | Matcher `Agent\|Task` only | Returns `allow` without running a Continuity policy check | Lightweight Codex boundary advice, not mandatory interception of all shell/Git effects; in Claude Code it opens native subagent cards |
| PostToolUse | Supported | Supported | Records tool activity and queues messages for the next `PreInvocation` | Bounded observation and changed worker-end/blocker/rule notices |
| Stop | Supported | Supported | Saves the handoff and returns `allow` | Completion/continuation checks, not inferred verification or review acceptance |
| SubagentStart / SubagentStop | Not supplied by this plugin | Supported | No corresponding hook | Observe native children, without invented PIDs, exit codes, success or complete reports. SubagentStop brings the bounded final answer to a native subagent card |
| PostToolUseFailure | — | Matcher `Agent\|Task` only | — | Blocks the native subagent card when the call fails |
| PostInvocation | — | — | No Continuity handler | Hook messages are delivered before an invocation |
| StopFailure | — | Supported | Observes `Stop` with `terminationReason=ERROR` | Record an error observation |
| SessionEnd / Notification | — | Supported | No corresponding hook | Observe host session end or configured quota notices where available |

Antigravity CLI 1.5.13 performs its own conversation compaction. Its hook contract has no compaction events. Continuity therefore saves the same bounded handoff at `Stop`, and verifies the saved generation before injecting it at startup or the first invocation of a later turn. In 1.5.13, `--conversation` goes straight to `PreInvocation`. Consecutive identical prompts can be distinguished by the first invocation’s initial step count when the host supplies it. See the [Antigravity hooks contract](https://antigravity.google/docs/hooks/?tab=cli).

**Native subagent cards.** When a Claude Code session in a registered project starts a native subagent with the `Agent` tool (`Task` before 2.1.63), Continuity creates one card per run; repeated or out-of-order hook events do not add cards:

- The title is `tool_input.description` and the body is `tool_input.prompt` (clipped to 4 KB); lane `native`, mode `patch`, assignee `claude-subagent:<subagent_type>`, and `created_by` is the session's own assignee. The card details record `origin` with `kind=native-subagent`; session, tool-use and agent ids are stored only as sha256.
- A foreground run's answer comes from `tool_response.content` in `PostToolUse`. A background run (`status=async_launched`) finishes at `SubagentStop` with `last_assistant_message`, or, when that is absent, the last assistant text in the final 256 KB of `agent_transcript_path`. A report handed back through `SubagentHandback` wins. The answer is clipped to 4 KB and stored as the card report.
- The card ends `ready-for-review`, not `completed`; the controller accepts it. Its `verification` and report state `native subagent; not verified by Continuity`: no dispatcher-run checks, diagnostics or review ran. On acceptance the completion gate lists that as a gap: `observe` records `would-refuse`, `enforce` needs owner acceptance or `--unverified-reason`.
- `PostToolUse` links `tool_use_id` to `agentId` exactly. When an older host launches a background run without returning `agentId`, `SubagentStop` matches the oldest open launch of the same type and records `origin.correlation=best-effort-type-and-order`.
- At most 30 cards per session per hour; beyond that one `native-card.rate-limited` event is written and no card is added. Project switch: `continuity collaboration context-set --project-id P --integration-root R --native-subagent-cards off|on` (default on); `context-show` reports `native_subagent_cards`.
- Through the SSH bridge, an answer crosses only when the session called `Agent`/`Task` within the last day; transcript paths and bodies stay local. Set `"forward_subagent_answers": false` in the bridge config to create cards without answers. `continuity bridge install` and the plugin hooks include `PreToolUse` and `PostToolUseFailure` (matcher `Agent|Task`) and `SubagentStop`; reinstalling does not duplicate them.

The Alpha35 plugin and source handoff retain SessionEnd and add resumable worker events, inbox wait/unread, job terminal state and actual-checkout observations. The [handoff implementation](field-workflows.md#development-source-controller-recovery-and-change-consumers) also includes read-time observations, consumer acknowledgements, dispatch snapshot checks and task aliases. Older installs require an upgrade and host reconnect.

Worker-end notices cover the project of the session's working directory. Another project's events reach a session only when it opts in: list the project in `CONTINUITY_WATCH_PROJECTS` (comma-separated project ids) or declare the session its controller with `continuity session bind --project-id P --provider claude --session-id OWN_SESSION_ID --task-id T --role controller`. Holding a controller lease under a shared name such as `claude-opus` does not opt a session in. Each job outcome is announced once: `attempt.finished` plus `job.*`, repeated rows, and `job.lost` followed by `job.completed` become one line with the final outcome.

Skills are instructions the model can load; MCP tools are callable operations; hooks run at lifecycle events. Notices are changed-only and do not guarantee waking an offline conversation. Managed attempt records require a worker running under supervision.

Automatic continuity recovers recorded state; it does not guarantee capturing every idea never written to a card or handoff.

The host must load and permit hooks. CONTINUITY_DISABLED=1 disables them temporarily. Check versions/entrypoints with doctor and inspect actual save/restore events. Installed configuration, controlled callback tests and naturally observed compaction/child lifecycles are distinct evidence.

<a id="context"></a>
## Code retrieval and context savings

```bash
# Substitute symbols and paths from the current repository
continuity context index --root .
continuity context lookup --root . --query parse_message --format brief --max-output-bytes 1024
continuity context search --root . --query 'parse_message' --path-prefix src --format brief --max-output-bytes 2048
continuity context dependents --root . --query include/parser.h --format brief
```

The incremental index covers Git-tracked files and returns positions/bounded excerpts. Indexed C/C++ includes and CMake links support reverse-dependency queries and directory aggregation; prompts can carry code routes too. This is not a complete compiler-semantic call graph. After a miss, narrow the source search rather than repeating the same empty lookup.

Brief omits the full hashed JSON receipt; use supported --format json for machine processing. Result counts and byte budgets follow each command's help, not one universal flag set: legacy packet does not accept every budget option. Consume paged changes from next_cursor, not clipped content as if it never happened.

<a id="knowledge"></a>
## Rules, memory, references and lessons

| Record | What it stores | When to use it |
|---|---|---|
| rules | Global/project constraints, audiences, versions and hashed long attachments | Workers/reviewers must receive the same applicable policy |
| memory | Scoped vocabulary, aliases and definitions | Shared terminology or abbreviations; not the whole conversation |
| reference | Standards, official OS/library docs and repositories, versions/sections and adoption rationale | Implement from primary evidence and retain what was actually checked |
| lesson | Project lessons and sourced corrections | Avoid repeating a mistake after a model/session change |

```bash
# Policies and source indexes remain separate records
continuity collaboration rule-add --project-id demo --rule-id focused-change --audience worker --text 'Stay within task scope; report actual checks and unverified items'
continuity rules export --project-id demo --audience worker --format text
continuity rules usage --project-id demo --since 30d
continuity memory add --project-id demo --scope project --entity-id debug-build --alias 'debug configuration' --statement 'This project Debug build configuration' --source 'Project build instructions'
continuity reference add --project-id demo --reference-id python-json --title 'Official Python JSON documentation' --source https://docs.python.org/3/library/json.html --kind official-library
continuity lesson list --project-id demo
```

Select worker/reviewer/controller or lane-specific policies. Rules history/affected shows revisions and workers with old snapshots; rules attachment reads long text by hash. Complete export never silently drops constraints; increase an insufficient budget explicitly. Collaboration prompt assembles rules, card instructions and attachment references.

`rules export` returns JSON with top-level `project_id`, `audience`, `rules`, `rule_count`, `rules_digest`, `complete` and `export_command`. `rules` lists active rules only; each carries `rule_id`, `text`, `audience`, `status`, `revision`, `updated_at`, `scope`, and optional `class`, `domains`, `kind`, `enforced_by`, `source`, `evidence_at` and `attachment`. The default `--audience worker` export includes only audience `all` or `worker` rules, so controller rules (audience `controller`) do not appear; use `--audience controller` for the controller view or `--audience all` to export every audience and lane. `rules show --project-id ID --rule-id ID` returns one rule's text and metadata (including retired rules) without an audience filter.

Rules import adopts an explicit rules manifest; rules check-mirror detects drift in generated policy files. Snapshot-export/snapshot-import exchanges selected rule snapshots, not entire native profiles.

Rule metadata and scoped delivery: `rules update` accepts `--class always|domain`, repeatable `--domain`, `--kind judgement|enforced`, `--enforced-by CHECK_ID`, `--source`, and `--evidence-at YYYY-MM-DD`. An `enforced` rule must point to a check in the integration ref's `continuity-checks.toml`; once that check exists, the rule is reported by the check instead of injected as prose. `rules context --project-id ID --role worker|collaborator|controller [--task TASK]` returns matching always and domain rules. Rules over the role budget (worker 8 KB, 4 KB of it always; controller 16 KB) are still delivered and flagged `over_budget` for `rules lint` to ask for a trim, never dropped in id order; the controller start packet carries only the rule count and the command to read them. `rules context-policy --all-rules` enables the project fallback that injects every active rule. `rules lint --project-id ID` checks duplicates, dead references, missing metadata, stale evidence, and generated copies; `--strict` treats warnings as failures. The CLI prints text by default, one finding per line: `<rules.json holding the rule>:<line of its entry>: <severity> [<code>] rule <id>: <message>; fix: <fix>; why: <why>`; project-wide findings such as the always budget point at rules.json and generated copies at the line in the copied file; the last line is `N errors, M warnings`. `--format json` keeps JSON (with path, line and why), MCP still returns JSON, and exit codes are unchanged. Cards accept repeatable `--domain`; without it, the lane and milestone supply the domain labels.

Built-in rule packs ship as package data. `rules pack list [--project-id ID]` shows each pack and, with a project, how many of its rules are active. `rules pack enable humanize-code --project-id ID [--domain LABEL]` inserts the review-checklist rules with `class=domain`, audience `reviewer`, domains `review` plus the supplied label, and `source=pack:humanize-code@1`; running it again changes nothing. `rules pack disable humanize-code --project-id ID` retires those rules and keeps their history. Review cards (lane `review`) and collaborator-role contexts for the named domains receive the rules through `rules context`; ordinary worker prompts outside those domains do not.

`rules usage --project-id P [--since 30d] [--min-jobs 20] [--format text|json]` shows, for the ended jobs of a window, what was actually opened. Per rule: how many jobs received it, and how many of them read a file, directory, skill or attachment it names (a rule that names no file cannot be judged and is never flagged). Per document (the rulebook files `AGENTS.md`, `CLAUDE.md`, `MASTER.md`, `STATUS.md` at any depth, and text files under a `docs/` directory) and per skill: how many jobs opened it, out of how many could, i.e. those dispatched after the path's newest add in Git, or all of them when Git cannot say. Per Continuity MCP tool: its calls and the jobs using it. A rule delivered, or a document available, to at least 20 jobs (`--min-jobs`) without one read is flagged as never opened. `--rescan` reads once, and keeps on their records, the output of ended jobs in the window that store neither usage nor reads (CLI only); a resumed job whose own packet carried no rules is given those of the job it continues. MCP reads the same report through `continuity_plan(action="rules.usage")`.

Worker and reviewer prompts also carry bounded style anchors: the five most recent commit subjects for the likely target files and one or two neighbouring modules chosen by name, size and import overlap. The block is omitted when the checkout has no Git history and stays within about 600 bytes.

Use reference import-tsv/export-tsv to exchange an existing source-index.tsv, without overwriting conflicts or existing output files. Record actual reading/adoption separately through reference record. Registering a URL proves neither reading, freshness nor correctness. Records default to the external data root, not native account/session files admitted to Git.

<a id="handoff"></a>
## Controller handoffs and unresolved work

Keep the controller plan shared rather than only in private chat. Handoff records the current batch, ordering, in-flight workers, pending decisions and next action. Commitments record promises that remain unfinished:

```bash
continuity handoff write --project-id demo --plan 'Fix the parser regression, then request independent verification' --next-action 'Check worker reports against actual verification' --pending 'Owner decision needed on compatibility'
continuity handoff show --project-id demo
continuity collaboration commitment-add --project-id demo --commitment-id compatibility-decision --text 'Waiting for the owner to confirm compatibility'
continuity collaboration commitment-list --project-id demo
```

`collaboration context-set --integration-base main` selects the project's default implementation base, distinct from a checkout HEAD. A locked `integration_base` in repository `.continuity/controller-profile.json` is also a project default. Worker prompt assembly includes the base and any available authoritative HEAD while stating that it grants no merge, push, deployment or ownership authority. Session bind declares controller/worker sessions and associates tasks/batches. Shared-scene refresh at controller compaction and batch recording respects role/lease boundaries; failed refresh remains a warning, not a successful new snapshot.

When `handoff show` is truncated, pending decisions, blocked cards, failed/interrupted attempts and report-without-card-update rows survive before ordinary changes. Fast handoff writes record a change cursor, so later reads inspect only newer events; rewrite an older handoff once to establish that boundary. The brief `unread` value means unacknowledged inbox messages and includes bulk acknowledgement plus archive commands. Acknowledging removes a message from unread; archive then moves it to recoverable storage.

The handoff `plan` keeps up to 4 KiB in `handoff show` (it was cut at 640 bytes when output was truncated, and at 300 characters in brief). Under a tight `--max-output-bytes` it still shrinks together with the other fields, after pending decisions and blocked/failed attention.

<a id="verification"></a>
## Verification, integration batches and decisions

### Checks and diagnostics

Register checks in `continuity-checks.toml` with `[[check]]` (`id`, `command`, `paths`, `severity`, `format` of `diagnostics`, `regex` or `exit-code`, optional `fix` and `why`). `continuity check` runs only the checks whose paths match the change; `--all` runs every check. It returns 1 on an error.

```bash
continuity check
continuity check --all --format json
continuity check stats --project-id demo --since 30d
```

Diagnostics read `path:line: error|warning [check-id] message`, followed by the fix and the reason. When a worker delivers `ready-for-review` (CLI or `continuity_report_final`), the diagnostics are added to the report; with the verification gate in `enforce`, an error refuses the delivery (`failed_gate=diagnostics`). The dispatcher also runs the checks itself after the job. `check stats` counts violations by check, executor and model.

`continuity lint-diff` analyses only the lines a change adds: `--base` names the ref to diff against (default: the project's registered integration ref, else `main`). It reports the patterns reviewers keep deleting as warnings (`[hygiene/<code>]`) and exits 0:

- `restating-comment`: a comment that repeats the code line it describes. At least 60% of its content words (identifier parts split on snake_case/camelCase and lower-cased, without language keywords, function words and `self`/`cls`), and at least two of them, occur in that code line.
- `forwarding-wrapper`: a function whose body is a single `return` or call and whose every argument is one of its own parameters passed through unchanged.
- `swallowed-exception`: an `except:`, `except Exception:` or `except BaseException:` branch whose body is only `pass`, `...` or `continue`, with no comment explaining why.
- `magic-number`: an inline numeric literal with an absolute value of 100 or more, or a duration-like count of seconds such as 60, 3600 or 86400. UPPER_CASE constant assignments, keyword defaults, unit divisors and test files are not reported.
- `unused-helper`: a new function with no reference in the repository other than its own definition. Decorated functions and framework-named ones (`test_*`, `setUp`, `visit_*`) are skipped.
- `near-duplicate`: a new function whose normalised AST (identifiers replaced by placeholders, literals kept) is at least 90% similar to another function in the same file or directory, with at least 20 nodes. Test files are not compared.

The Python rules read the AST of the new file and report only nodes on added lines. JS/TS, Go, Rust, C/C++ and C# get token heuristics for comments and numbers only; the other rules are skipped there.

```bash
continuity lint-diff
continuity lint-diff --base main --format json
```

Registered in `continuity-checks.toml` with `severity = "warning"` and `format = "diagnostics"`, `continuity check` runs it when the change matches `paths`; each diagnostic carries its own `hygiene/<code>`.

Reports attach to cards rather than remaining buried in logs. Manual workers can submit one too:

```bash
# Use a real final report file from the task
continuity collaboration task update --project-id demo --task-id parser-fix --status ready-for-review --report-file /persistent/path/report.md
continuity collaboration task show --project-id demo --task-id parser-fix --include-report --format brief
continuity help batch-add
continuity help decision-add
```

Branch, commit, landed_commit and released_in store the corresponding Git facts. --verification-json separates checks from unverified items and binds evidence to a real commit. Batch-add records cards, baseline, result commit, verification, metrics and exception decisions. Decision-add retains real approval sources/corrections; status-render generates a projection.

Task update can set metadata and merged in one call when required evidence is present; `task merged … --batch …` uses an existing batch. Neither performs Git merging, fast-forwarding or push. Evidence gaps remain visible, overrides require reasons, and metadata cannot manufacture user approval.

Non-code decisions may omit a commit. If a commit is supplied, it is still strictly validated as a Git object identifier.

<a id="usage"></a>
## Measurement, model routing and availability

```bash
continuity observe report --project-id demo
continuity collaboration scenarios
continuity collaboration recommend --project-id demo --scenario quick-triage --busy-model grok
continuity quota report --project-id demo
continuity dispatch-health show --project-id demo --format brief
continuity worker usage --project-id demo --since 7d --by model
continuity worker usage --all-projects --since all --rescan
```

Observe distinguishes actual output/hook bytes, estimated replacement output, index caches and provider token/prompt-cache counters; net byte estimates may be negative. Explicit usage import reads Claude/Codex counters in place on the owning host/profile, not transcript bodies saved into the registry. Session binding attributes increments after its baseline to tasks/batches. Missing provenance, price or comparison data remains unknown; cache hits are not causal token savings.

Longitudinal benefits such as effective context-window utilization and work completed between compactions still require real-session comparisons; these counters alone do not establish them.

Run these only on that session's owning host/profile; substitute its actual session ID and local file:

```bash
# Collect in place; do not copy foreign accounts or raw sessions here
continuity session bind --project-id demo --provider claude --session-id OWN_SESSION_ID --task-id parser-fix --role worker
continuity observe ingest-usage --root . --provider claude --session-id OWN_SESSION_ID --transcript /path/on/owner/session.jsonl
```

Recommend considers scenario fit, actual run counts/duration and recorded cooldowns. Daily and expensive expert pools are distinct; restrict eligible-model or declare busy/unavailable models. It does not dispatch, guarantee exact equal shares or know unrecorded account capacity. Quota records known availability/limits and explicitly approved handoffs, without a promise of automatic native Claude quota queries.

`worker usage` aggregates the usage of ended jobs, grouped `--by model` (default), `card` or `assignee`, within `--since 7d`, `12h`, `90m`, a timezone-bearing ISO timestamp or `all`. Each group lists jobs, completed and failed, total and median tokens, cache hit ratio, median wall seconds and the failed tool-call ratio; jobs without reported usage are counted apart and never as zero. `--rescan` reads the output of ended jobs in the window that store no usage and keeps the result (CLI only). MCP reads the same report through `continuity_plan(action="worker.usage")`.

`quota record` names the missing `--official-subscription` flag instead of implying that token counts are subscription limits. When a worker observes a clear usage limit and reset time, an official-subscription origin/model is recorded automatically. Without a usable reset, dispatch pauses with an unknown reset rather than inventing one.

`quota report` also lists `model_status` for each configured model: recorded running-job counts, the latest quota/rate-limit/capacity/authentication error (time, class, one-line excerpt and `available_at` when known; from dispatch health or recent job results), and recorded subscription counters. Models without counters, such as those behind wrapper adapters, show remaining quota as unknown; the latest provider error is the only signal in that case. Only the newest error per model is retained. `--format` defaults to `json`, with a 65,536-byte output limit. `--max-output-bytes` sets the byte limit for JSON or text output. Text output prints account readings first, then models with running jobs, unexpired counters or provider-limit errors from the last 7 days, followed by a summary of other models. If output exceeds the limit, only complete rows are omitted and the result ends with `... N more rows; use --format json`. For example, run `continuity quota report --project-id demo --format text` to request bounded text output.

`dispatch-health show` now explains the failure class, provider reason, task/attempt, observation time, reset, optional `account` (with its sibling adapters) and automatic resume reason; `dispatch-health clear` accepts `--account` or `--model`. Capacity scope is included in controller status and reservation inventory.

<a id="advanced"></a>
## Owner Notification Channel

`notify` sends task summaries, owner actions and approvals to Telegram, and writes the owner's replies and button choices back to the collaboration inbox. It can also send, alongside Telegram or instead of it, to Feishu, DingTalk, WeCom and other webhooks. It is optional and off by default.

```bash
# Keep the token in a file only the current user can read; bind prints a one-time link to open and send from the phone
continuity notify bind --token-file ~/.config/continuity/telegram-bot-token --project demo --recipient controller
continuity notify service install   # runs after login; or run continuity notify serve in the foreground
continuity notify status
continuity notify send --text "Build finished" --option "Continue" --option "Pause"
continuity notify action --title "Confirm the deploy window" --detail "Can we deploy tonight?" --step "Reply with a time"
continuity notify stage --title "Stage one" --summary "The API and tests are done" --next "Start integration"
```

`bind` accepts only the account that sends the one-time code in a private chat, and saves it after the terminal confirms; with a known Telegram user ID, `notify configure --owner-id` also works. `unbind` stops using Telegram and keeps the other settings.

### Webhook Notifications

With the optional extra `pip install 'continuity-plane[webhooks]'`, proactive notifications, questions, stage reports and alerts are also sent as plain text to webhooks through [Apprise](https://github.com/caronc/apprise). Feishu, DingTalk, WeCom, Lark, Slack and Discord accept the webhook address copied from their admin pages; other services use an Apprise URL such as Teams `workflows://`, ntfy `ntfys://`, Bark `barks://`, e-mail `mailtos://` or generic `jsons://`.

```bash
# The address carries credentials; keep it in a file only the current user can read. The config stores only the path
continuity notify sink add --name feishu --url-file ~/.config/continuity/feishu.url
continuity notify sink test --name feishu
continuity notify sink remove --name feishu
# Without Telegram: configure the project only, then add a webhook
continuity notify configure --project demo --recipient controller
```

`--project all` makes the channel follow every registered project, including ones registered later: each pass picks up new projects and, in topic mode, gives each a topic. Combine it with named projects to keep them first; the first is the default: `--project continuity-plane --project all`.

Webhooks are one-way: buttons appear as a list of choices, and answers are given in Telegram or with `notify answer`. Replies to Telegram commands and message edits are not forwarded. Do not enable signature verification on a Feishu bot; use a keyword or an IP allowlist instead. For DingTalk, append the signing secret to the address as `&secret=SEC...`.

### Running and Platforms

`serve` is a single long-poll process with no inbound port; one runs per host, and a second start exits at once. `service install` writes a systemd user unit on Linux, a launchd agent on macOS and a per-user login entry on Windows, which needs no administrator rights; in the background the log is `owner-channel/serve.log` under the data directory. Native Windows installs and runs directly; keep the token and address files under the user profile, whose permissions protect them.

The channel accepts messages only from the configured owner in a private chat and ignores everything else. In Telegram, use `/status`, `/panel`, `/list`, `/waiting`, `/report` and `/timers`, and add scheduled reports with `/every 09:00`, `/every 2h` or `/in 30m`.

### Display

- Buttons are coloured by purpose: approve green, reject and failures red, the main action blue. Handled buttons turn grey and keep the choice, for example "✅ Partly approved / ☑ commit / ☐ push".
- Times follow the owner's phone time zone and language, and relative times keep themselves current. Long text is collapsed.
- Stage reports, completion digests, progress reports and alerts are rich messages (headings, tables, expandable sections). When the API or the app refuses them they fall back to the classic format; webhooks always get plain text.
- `/status` can be pinned and is then checked every 5 minutes and edited in place when it changes. `/panel` sends a pinned widget: tap a project to switch, a task to open its card, refresh for fresh data. Widgets show only in the private chat and cannot be forwarded or copied.
- After a reply is forwarded, 👀 appears on the owner's message; it turns into 👌 once the recipient reads it.
- The second confirmation of a medium-risk approval is an ephemeral message only the owner sees. It only confirms: if it disappears or is cancelled, nothing is decided.
- With topic mode turned on for the bot in @BotFather, the channel creates one topic per project: that project's cards, questions, approvals and reports go there, and a message written in a topic goes to its project. Without topic mode everything stays in one chat.

Agents can send without the `notify` command: the body of `collaboration inbox send --recipient owner` can be plain text or a JSON card with `"owner_card":1`, which supports custom buttons, `action`, `stage` and `approval`. When the owner replies to a message, the reply returns to its sender with the original text.

When an agent needs the owner to decide, it uses `continuity_ask_owner` (outside the default tool list, callable by name) or the commands below. Worker/reviewer sessions (and any session with `CONTINUITY_TASK_ID`) route questions to the controller inbox first by default; the controller can then decide whether to ask the owner. Set the project policy with `context-set --worker-owner-questions off|controller-first`. Questions are durable and shared by the phone and the CLI. The first answer wins and returns to the asker as an inbox message. The asker is told if a question expires unanswered. Answers must identify their source: `answered_by=owner` relays the owner's words, while `answered_by=controller` records the controller's own decision. Controller answers are labeled “主控代答”, do not wake the asker, and cannot turn expired questions into answers.

```bash
continuity notify ask --project demo --asker controller --question "Can we deploy tonight?" --option "Yes" --option "No"
continuity notify questions --project demo
continuity notify answer --project demo --question-id q-0123456789 --text "Yes" --answered-by owner
```

The channel alerts at once when a task fails, is interrupted or blocks, and folds finished tasks into an hourly digest per project. From 23:00 to 08:00 it pushes failures only. Cards and stage reports can carry measured results and attachments: jpg, jpeg, png and webp as images (up to 10 MB), gif as a looping animation and mp4 as a streamable video (up to 50 MB each), at most 20 per card; attachments must come from a directory set with `notify configure --evidence-root`. Every attachment that does not go out is reported: the owner sees the file name and reason (no path), the card's sender gets the full path, the reason and the supported formats in its inbox, and `notify stage` with attachments returns `attachments`. `notify stage --file` sends zip, pdf, docx, xlsx, pptx and original images or videos unchanged under their own name (up to 50 MB each, at most 20 together with `--image`); it refuses files whose name looks like a credential, and zips that contain one. A burst that hits Telegram's rate limit waits the time Telegram asks for and retries. `--wake project=command` sets a wake command, which receives the message on stdin and runs without a shell. Questions and approvals marked `resume_on_answer` wake the agent when answered. Other replies only queue, and the owner can press a button to wake it.

An approval records a decision and the requester acts on it: low risk takes one press, medium risk needs a second confirmation, and high risk cannot be approved in the channel yet. An approval with `items` can be approved in part. Decisions are written to the change log. The channel runs no shell and holds no controller authority. Send summaries only, with no code, logs, paths or secrets. Telegram bot chats are not end-to-end encrypted.

## Controller Wake

To move to a new thread, set `CONTINUITY_CONTROLLER_TOKEN` to the old lease token and run `continuity controller takeover --project-id demo --from previous --owner current` in the new T3 session. It checks the previous owner, rotates the token, redirects wake messages and records a `controller.handoff` event. Save the new CLI credential privately and update the MCP server environment. Only the project owner should use the recorded `--owner-override` flag to recover a lost token. Both `controller acquire` and takeover use `--wake-target THREAD` before `T3CODE_THREAD_ID`. Takeover requires a thread. Acquisition without one leaves routing unchanged.

For a bridge, set `CONTINUITY_CONTROLLER_TOKEN` on the trusted MCP server. Do not put the lease in logged client arguments. The server checks the project lease before acting as its holder. If routing differs, `controller start` and dispatch show a repair command. With no target, start shows the setup command. Registering a thread alone does not install a relay. On a new host, run setup once.

The simplest way in: run one command inside the controller's T3 session. It reads the session's `T3CODE_THREAD_ID`, checks the thread with `t3 thread show`, registers the target on the state host (`--remote`), installs the relay service with the absolute `t3` path, and sends this thread one "connected" test message:

```bash
continuity controller wake-relay setup --project-id demo --remote state-host --remote-root /srv/project --owner CONTROLLER --controller-token-file ~/.config/continuity/demo.lease
```

The controller start packet (`controller start`) reports `waiting_for_workers` (running/queued job count), `unacknowledged_job_ends` (undelivered or unacknowledged job-end wakes) and `handoff_age_days`. When the handoff is older than 2 days it adds a `STALE HANDOFF` line with the number of commits on the integration ref since the handoff, up to 8 commit subjects and the number of cards changed since. When the project has no wake target it adds a `NO WAKE TARGET` line saying worker completion will not be pushed to this session, with the setup command above. These lines are optional: when the packet budget is tight the commit subjects are dropped first, and they never turn the packet into `needs-expansion`.

When the state and the session are on one machine, drop `--remote` and `--remote-root`; `--no-service` only registers, and `--no-test` skips the test message. The test takes the real path: setup records a test wake request on the state host and reports `ready` only after the installed service delivers it; on timeout it reports `attention` with the command to read the log. Each project gets its own service (`continuity-controller-wake-relay-<project>`), so running setup for another project does not overwrite it; reinstalling restarts the service, and `replaced` in the result says whether an existing unit changed. The commands below run each step on its own.

When a worker job reaches a terminal state (completed, failed, interrupted or lost), teardown only appends one `controller.wake-requested` event to the local change journal (job, task, model, status, failure_class, the first report line and the tool the controller should call next) and records a `pending` wake delivery record. It never contacts the controller host and never blocks the worker. A separate `wake-relay` claims and retries pending wakes idempotently by `wake_event_id`: success transitions the delivery record to `sent` and journals `controller.wake-delivered`; failure keeps it `pending`, journals `controller.wake-failed` and retries with exponential backoff from `--retry-delay-seconds` up to `--max-retry-delay-seconds`; reading `worker report` transitions it to `acknowledged` (`controller.wake-acknowledged`); and re-dispatching or closing the card transitions earlier unacknowledged records to `superseded`. Both `controller start` and `inbox` show undelivered or unacknowledged job ends.

```bash
# 1. Register the target (no credentials; with a controller lease only its holder may change it)
continuity controller wake-target set --project-id demo --type t3-thread --thread THREAD_ID
continuity controller wake-target set --project-id demo --type command --argv-json '["/usr/local/bin/send-to-controller", "-"]'
continuity controller wake-target show --project-id demo
continuity controller wake-target clear --project-id demo
# 2. Deliver: one pass, or a polling loop on the state host (groups job ends within 20s by default)
continuity controller wake-relay --project-id demo --once --group-window-seconds 20
continuity controller wake-relay --all-projects
# 3. Run at login (systemd user unit / launchd / Windows Run); the log is controller-wake-relay/serve.log under the data directory
continuity controller wake-relay service install --project-id demo --t3-executable /absolute/path/t3
continuity controller wake-relay service status
continuity controller wake-relay service uninstall
```

A `t3-thread` target runs `t3 thread send <thread> -` with the message on stdin. The relay host decides what runs, not the target stored on the state host: the relay uses its own `--t3-executable` (default `t3` on PATH; login services get a minimal PATH, so pass the absolute path when installing the service), a path stored in the target is never executed, and the thread must be a plain ID. A `command` target runs its stored argv with the message on stdin only when the relay was started with `--allow-command-targets`; otherwise the attempt is recorded as a `wake-failed` that says why. A changed target on the state host therefore cannot make the controller host run another program. argv may not carry token or password assignments; authentication stays native to the relay host.

When the controller session lives on another machine, run the relay on the controller host with `--remote`, so claiming and reporting go over SSH to the state host while delivery happens locally:

```bash
continuity controller wake-relay --project-id demo --remote state-host --remote-root /srv/project
continuity controller wake-relay service install --project-id demo --remote state-host --remote-root /srv/project --t3-executable /absolute/path/t3
```

`--remote-root` must be the project root registered on the state host, which needs `continuity-remote-cli`; add `--remote-data-root` when its data directory is not the default. This mode takes exactly one `--project-id`. One relay runs per project; a second for the same project exits at once and points at `service status`, while relays for different projects can share a host and a data directory.

A single-job message is `key=value` lines: project_id, task_id, job_id, status, model, failure_class, reason, error_excerpt (the provider's last error on a failure), report_summary, next_tool, next_action and wake_event_id. Multiple job ends in the same project finishing within `--group-window-seconds` (default `20`; `0` disables) are grouped into one notice with one line per job and a shared `cohort_id`. `next_action` is the read-only tool the controller should call next: `continuity_worker_report` after completion or failure, `continuity_worker_jobs` when the process was lost. Delivery is at least once: a relay that crashes after delivering but before reporting delivers once more after the backoff, and the log plus the `wake-failed` / `wake-delivered` events record every attempt. After 30 failed attempts by default the relay journals a final `wake-failed` with `exhausted=true` and stops (`--max-retry-attempts 0` never gives up). The relay does not filter content and makes no decision for the controller.

### No wake while a worker only waits for a queued build

A worker may hand a build to another machine, end its turn and write `WAIT_RC=<absolute result file>` in its report; the project's own queue resumes the card once the file exists. A project can keep the controller asleep for such an end. It is off by default, and a project without this setting behaves as before.

```bash
continuity worker external-wait set --project-id demo --queue-file /srv/queue.txt \
  --pattern '^#wait-rc=(?P<files>\S+) demo {task_id} '
continuity worker external-wait show --project-id demo
continuity worker external-wait list --project-id demo   # held tasks, result files, times and outcomes
continuity worker external-wait off --project-id demo    # turn it off
```

`--queue-file` is the queue file on the state host. `--pattern` is a regular expression for a line that means "registered"; repeat it for several forms. Each one must contain `{task_id}` and a `(?P<files>…)` group (comma-separated paths) that holds every result file in the report, or the setting is refused. A line the queue has rewritten without the file list no longer counts.

The wake is held only when all of these are true: the job is `completed` with no `failure_class` or `reason`; the first or last paragraph of the report has a line that starts with `WAIT_RC` (code blocks and quotes do not count) and names an absolute path ending in `.rc` (or named `rc`); the controller has no unread message about the card (from its worker, or to the lease holder or dispatcher), and one that arrives during a hold releases it at once; and the queue file has a matching line. A queue usually registers the wait after the job ends, so an unmatched end waits `--grace-seconds` (default 420) before waking; a line that disappears gets the same time. A wait older than `--max-wait-seconds` (default 21600, counted from the job end) wakes as usual. A failure, a timeout, an unreadable report or queue, or a hold that cannot be saved wakes at once. A wake sent late carries `wait-not-registered`, `wait-overdue`, `wait-unread-message` or `wait-check-failed` in `reason`.

When the queue rewrites a registered line into a runnable one without the file list, name that form with `--activated-pattern` (repeatable; it must start with `^` and contain `{task_id}`), for example `'^demo {task_id} '`. A held end that sees such a line stays held for up to `--activation-grace-seconds` (default 1800, counted from the first sighting, at most 3600), never past the maximum wait; if no resume has started by then it wakes with `wait-resume-stalled`. Without the setting nothing changes.

Also, when every result file in the report already existed before this run started, the marker is left over: the end wakes as usual and records `wait-results-already-there` as `release_reason` (files the state host cannot see are not judged).

Holding does not discard anything: the delivery record stays `pending`, the change log gets `controller.wake-held` (and `controller.wake-released` if the wake is sent after all), and the unread list in `controller start` and `inbox` marks it `held`. Reading the task report does not cancel the overdue wake; a new run of the card or closing the task turns the record into `superseded`.

Rollback: after `external-wait off` the next relay pass sends every held notice. Going back to an older version does the same, because it ignores the new field and treats these as ordinary pending records. A resident relay loads new code only after a restart; with `--remote` the claim runs on the state host, so upgrading that host is enough.

## Workspaces and Storage Cleanup

`storage` registers the workspaces, scratch, evidence and worker-job directories that workers and delegates create, and cleans them up safely when their card ends. It previews by default; only `--apply` deletes.

```yaml
# storage-tiers.yaml: the project declares its machines and tiers; Continuity ships no paths
schema_version: context.storage-tiers/v1alpha1
machines:
  build-1:
    local_tiers: [hot]
tiers:
  hot:
    kind: filesystem
    declared_roots: [/srv/work]
```

```bash
continuity storage register --project-id demo --config storage-tiers.yaml --task-id task-a \
  --machine build-1 --tier hot --path /srv/work/task-a --kind workspace --class scratch
continuity storage report --project-id demo --config storage-tiers.yaml --orphans   # usage, free space, unregistered dirs and suggested owners
continuity storage gc --project-id demo --config storage-tiers.yaml                 # preview
continuity storage gc --project-id demo --config storage-tiers.yaml --apply
```

Cleanup touches only registered scratch locations under a declared root whose card is completed, merged, superseded or idle. Git worktrees are removed with `git worktree remove` and keep their branch. Uncommitted or untracked files, an in-progress rebase or merge, a locked worktree, or a standalone clone holding commits its origin lacks all block removal, and the result says why. Subdirectories inside a repository are never deleted. Worker-job directories only have the `output.jsonl` of finished jobs cut to its tail. `report` shows used, free and quota bytes per tier and, above `capacity.high_watermark_fraction` (default 0.85), lists the largest removable locations first; unregistered directories are only reported, with a suggested card from card worktrees and branches.

Run `continuity storage remote-gc --project-id demo --host build-1` to preview linked worktrees with job receipts on an execution host. Use the job's exact SSH target. Jobs must have ended at least 24 hours ago by default (`--min-age-hours` overrides this). Only `--sizes` measures disk usage. A controller with an active lease can add `--apply` to remove worktrees one at a time without deleting branches.

For adapters that mirror the same absolute path without recording `execution_host`, set `project_id: demo` and `execution_hosts: {build-1: [adapter-a, adapter-b]}` in the file passed to `--config`. The mapping is empty by default.

Open cards and active jobs in any project protect overlapping paths, except claims on the home directory or above it. Under the locks `--apply` only renames a worktree into `.continuity-removing/` beside it; the recheck and deletion run unlocked, so a new job can rebuild the original path at once. A changed checkout is moved back, or left for a person if the path is taken. The next `--apply` finishes interrupted removals and repairs a registration left stale by a cut rename, also when a new job is waiting for the old path.

Run cleanup as the worker account. If a process under that account has an unreadable working directory, cleanup ignores it and counts it in `ignored_unreadable_own_processes` only if its `comm` exactly matches `systemd`, `(sd-pam)`, `sshd-session`, `fusermount3`, `sftp-server`, `ssh-agent` or `sshd`. Any other name or an unreadable name blocks removal. Processes of other users with unreadable working directories count only toward `unreadable_other_processes`.

Anything written into the moved directory after the recheck is deleted with it.

Set `project_id: demo` and `retention.build_outputs: [dist]` to allow ignored top-level build directories. Set `automation.remote_gc_host: build-1` to include this host in `storage gc` without `--machine`. This is off by default and does not create a schedule.

## Remote, coordination and advanced commands

```bash
continuity --remote state-host --remote-root /srv/project collaboration task list --project-id demo --format brief
```

Explicitly configure SSH aliases, project roots and owning-host adapters. Bridge install forwards controller hooks; retrieval can run on the state host or use exact-root bridge_config mappings. Keep profiles separate; do not move native accounts, sessions or quota data. There is no arbitrary remote file/process administration API. Store recoverable work persistently; temporary storage is for reconstructible buffers.

| Command family | Purpose and boundary |
|---|---|
| controller acquire/renew/status/host-capacity/run | `acquire --controller-token-file PATH` reads the lease token from PATH (16–128 characters of letters, digits, `_`, `.`, `-`) and always prints the active token; enforces outer client-family plus cross-project `--channel-limit`/`--model-limit` gates, status summaries and cooperating serialized integration; cannot stop Git outside the tool. Upgrade all dispatchers before first guarded-v4 activation |
| controller wake-target/wake-relay | worker teardown only appends `controller.wake-requested`; the relay delivers it with a persistent cursor to the registered T3 thread or command, journals wake-delivered/wake-failed and retries with backoff; `--remote` runs on the controller host and reads/writes the state host over SSH; see [Controller Wake](#controller-wake) |
| collaboration effect request/list/update | External-operation requests, approvals and receipts; not automatic push/deploy execution |
| collaboration outbox-replay/repair-events | Recover execution facts retained during metadata I/O failures and inspect legacy cursor problems; apply repairs explicitly with backup |
| init/verify/attach, state/status/workspace | Project profiles, existing governance adoption and State/projections; optional advanced layer |
| resume/inspect/autorun/checkpoint/work | Revision/claim/authorization/validator-gated Work recovery and commits; not prerequisites for ordinary Todo/MCP |
| decision/constraint, export/import/rollback | Authoritative planning metadata and verified State backup/rollback; bundles do not cover the entire external collaboration root |
| plan inspect, worktree-inventory, skills-audit, storage inspect | Bounded plan routing and worktree/skill/persistence audits; cleanup is under [Workspaces and Storage Cleanup](#workspaces-and-storage-cleanup) |

### Account pools and quota export

`continuity account list|show|pause|resume|pace` manages the local account labels already referenced by `worker configure --account`; adapters on the same provider, execution host and configured account home share a pause. Adapters without a label or home retain an implicit per-model account for compatibility. Configure the native profile directory with `worker configure --account-home`; it remains local and is not returned by web APIs. `account pace ID --slack-percent N` adds an optional window pacing gate, and `quota report` reports its eligibility/headroom. A pause accepts an optional timezone-bearing `--resets-at`; otherwise only an operator `account resume` clears it. Account metadata contains no credential material.

`continuity quota export --format t3` emits the version-1 account/window shape consumed by T3. The read-only board endpoints `/api/quota` and `/api/quota/t3` return account status and that export without exposing config-home paths or credentials. Provider quota observations are not polled by these endpoints.
