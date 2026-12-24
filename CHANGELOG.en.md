# Changelog

Adoption: [deployment](docs/deployment.en.md), [recent release notes](docs/releases.en.md), [current coverage/known gaps](docs/validation.en.md). Historical entries retain their original scope. Regular GitHub Release classification does not remove alpha semantics.

## 0.1.0-alpha.56

- **Changed:** a worker that exits normally no longer counts as submitted. It must call `continuity_report_final` or `continuity_review_request`, or set the card to `ready-for-review`; otherwise the card stays `active` and the controller is told.
  **行为变化：** 执行者正常退出不再等于提交评审。须调用 `continuity_report_final` 或 `continuity_review_request`，或把卡片改为 `ready-for-review`；否则卡片保持 `active` 并提示主控。
- **Changed:** questions that workers and reviewers ask with `continuity_ask_owner` go to the controller first. Use `context-set --worker-owner-questions off` to let them ask the owner directly.
  **行为变化：** 执行者和评审者用 `continuity_ask_owner` 提的问题默认先交给主控，不直接打扰所有者。用 `context-set --worker-owner-questions off` 恢复直接提问。
- **Changed:** only cards that review something receive the review instruction automatically: `review` cards and those opened by `continuity_review_request`. Other `scout` cards get just their own task.
  **行为变化：** 只有评审卡自动带评审要求，包括 `review` 卡和 `continuity_review_request` 开的卡；其他 `scout` 卡只收到自己的任务内容。
- Project memory: controllers record, look up and replace the owner's decisions with `continuity_remember` or `continuity memory project`, see a summary of at most 2.5 KB at start and after compaction, and can import a curated list. The controller tool list grows by about 0.9 KB; workers are not listed the tool.
  项目记忆：主控用 `continuity_remember` 或 `continuity memory project` 记录、查询和取代所有者的决定，会话开始和压缩后看到不超过 2.5 KB 的摘要；附带整理稿导入器。主控的工具清单增加约 0.9 KB，执行者不列出该工具。
- Project memory search: `continuity memory project search` looks through decisions, panel answers and stored owner messages, with decisions still in force first.
  项目记忆搜索：`continuity memory project search` 同时查找决定、面板回答和已保存的所有者消息，仍有效的决定排在前面。
- A project can store the messages its owner types into controller sessions (`continuity memory project capture --on`). Off by default; recognised passwords and tokens are masked before storage. Masking works by rules and cannot promise to find every one.
  可按项目保存所有者在主控会话里输入的消息（`continuity memory project capture --on`）。默认关闭；保存前遮盖识别出的密码和令牌。遮盖按规则识别，不能保证找出每一个。
- Interactive answers in chat: controllers use `continuity_present_answer_ui` to show tables, charts, comparisons and forms, where the owner can answer a question, edit a card or start the next round. Every button states what it will do; a page expires after 24 hours. The host must support MCP Apps, otherwise text is shown.
  聊天里的交互式回答：主控用 `continuity_present_answer_ui` 显示表格、图表、对比和表单，所有者可直接回答问题、修改卡片或让主控开始下一轮。每个按钮旁写明将执行的操作；页面 24 小时后失效。宿主须支持 MCP Apps，否则显示文字。
- The status panel can keep refreshing between turns (needs an HTTPS board address the host can reach) and shows how each card closed.
  状态面板在对话回合之间可继续刷新（需配置宿主能访问的 HTTPS 看板地址），并显示卡片的收尾结果。
- Jobs record why they stopped and which model answered; a refusal does not count as completion.
  作业记录停止原因和实际回答的模型；模型拒绝回答时不算完成。
- `worker verify` repeats the closing checks in the job's own worktree; `worker verify-stop` stops a running check.
  `worker verify` 在作业自己的工作树里重跑收尾检查，`worker verify-stop` 停止正在运行的检查。
- Dispatch reports commits that never reached the task branch, so work is not left behind.
  派发会提示没有进入任务分支的提交，避免成果留在别处。
- Projects can enable `worker external-wait`: a job end that only waits for a queued resume does not wake the controller; missing registration, failure, overlong waits and unread messages to the controller about the card still do. `--activated-pattern` recognises the line a queue rewrites on activation and keeps the hold up to 30 more minutes. Off by default.
  项目可开启 `worker external-wait`：执行者只是在等队列续跑时不唤醒主控；漏登记、失败、等待过久，以及本卡有主控未读消息时仍唤醒。`--activated-pattern` 可识别队列激活后改写的行，再保留最多 30 分钟。默认关闭。
- Worker kill guard: Linux workers can be limited to ending only the processes they started; needs Landlock ABI 6. Off by default; the card, then the project, then the environment variable decide. When on, `sudo` and similar helpers stop working and some details of other processes cannot be read; commands sent to another machine over `ssh` are not covered.
  防误杀（worker kill guard）：可让 Linux 子控只能结束自己启动的进程，需要 Landlock ABI 6。默认关闭；按任务卡、项目、环境变量的顺序决定。开启后 `sudo` 等提权程序失效，也读不到其他进程的部分信息；经 `ssh` 转到另一台机器的命令不受保护。
- Each job can have a memory limit (`context-set --worker-memory-max` and related options, through systemd). Without systemd the job runs as before and this is recorded; jobs ended by the limit have their own failure class.
  可为每个作业限制内存（`context-set --worker-memory-max` 等，使用 systemd）。systemd 不可用时照常运行并记录；因内存超限结束的作业单独分类。
- `continuity storage remote-gc` previews finished Git worktrees on an execution host and removes them only with `--apply`. Worktrees with uncommitted changes, unsaved commits, a running process or an open card are always kept.
  `continuity storage remote-gc` 预览执行主机上已用完的 Git 工作树，加 `--apply` 才移除。有未提交改动、未保存提交、占用进程或未关闭卡片的工作树一律保留。
- The integrity scan marks commits that delete, skip or loosen tests. It only warns; turn it off with `context-set --integrity-scan-mode off`.
  完整性扫描标出提交里删除、跳过或放宽测试的改动，只提醒不拦截；`context-set --integrity-scan-mode off` 可关闭。
- Controller tokens can be read from a private file with `--controller-token-file`, so they no longer appear in command lines or remote commands.
  控制者令牌可用 `--controller-token-file` 从私有文件读取，不再出现在命令行和远程命令里。
- Fixed wake delivery: each wake arrives once, repeated wakes are merged and none are dropped; owner answers are delivered on their own.
  修复唤醒：每次唤醒只送达一次，合并重复唤醒，不再丢失；所有者的回答单独送达。
- Fixed the inbox: large inboxes are listed without reading every message first; messages are kept per recipient and acknowledged mail is archived.
  修复收件箱：消息很多时可直接列出，不必先读入全部内容；按收件人保留，已确认的消息归档。
- Fixed closing checks: one suite runs at a time and waits when memory is low; a long list of changed files no longer blocks it; only an identical check that passed is reused.
  修复收尾检查：同一时间只运行一套，低内存时等待；改动文件很多时不再卡住；只复用完全相同且已通过的检查。
- Fixed who answered: an answer given by the controller is marked as such and never recorded as the owner's.
  修复所有者回答的归属：主控代答会标明，不会记成所有者本人的回答。
- Fixed the terminal board: it exits when its terminal is gone.
  修复终端看板：终端断开后自动退出。
- Fixed the install backup: it contains state files only, stays under 1 GiB and never copies the whole data directory.
  修复安装备份：只备份状态文件，大小限制在 1 GiB 以内，不复制整个数据目录。

## 0.1.0-alpha.55

- Fixed: controller memory deduplicates by `record_id`, with an approved private record taking precedence over a shared copy with the same ID. A bound shared copy stops for its source member after private revocation, expiry, consent withdrawal or rewrite, while other members may still receive the reviewed repository copy. Older unbound copies remain repository data.
  修复：主控记忆按 `record_id` 去重，获批私有记录优先于同 ID 的共享副本；带来源绑定的共享副本在来源成员的私有记录撤销、过期、撤回同意或改写后停止注入，但其他成员仍可接收已评审的仓库副本。旧版无绑定字段的共享副本继续按仓库数据读取。
- Fixed: memory decisions use the session's `CONTINUITY_ASSIGNEE`, or the member when it is unset; `channel` and session ID are informational. Workers and reviewers cannot read member-private memory. `--public-only` skips the caller's bound shared copies while retaining other members' copies. Memory is separate from the project State audit.
  修复：记忆的审批和撤销以会话的 `CONTINUITY_ASSIGNEE` 为准，未设置时使用成员身份；`channel` 和会话 ID 只提供记录信息。执行者和评审者不能读取成员私有记忆；`--public-only` 会跳过调用者自己的带绑定共享副本，但仍读取其他成员的副本。记忆与项目状态（State）审计分离。
- Upstream failures identify their source; repeated failures pause dispatch for the affected channel.
  上游失败会标明来源；某个渠道连续失败时会暂停派发。
- Job usage records the provider and model that served each request; each job has a separate temporary directory, retained for seven days after it ends.
  作业用量按实际处理请求的服务提供方和模型记录；每个作业使用独立临时目录，结束后保留 7 天再清理。
- Quota reports show real account readings first and bound their output size; expired counters are labelled as expired at reset, and report size does not cause failure.
  额度报告优先显示实际账户读数；报告限制输出大小，已过重置时间的计数器标记为“在重置时已过期”，不会因报告内容过大而失败。
- After the hooks are installed and trusted, the `SessionStart` and `UserPromptSubmit` hooks deliver global rule changes to Codex sessions.
  安装并信任 Codex hooks 后，`SessionStart` 和 `UserPromptSubmit` hooks 会向 Codex 会话提供全局规则更新。
- Reviews skip the full suite when no files changed; unchanged failed jobs are not re-verified, and passing verification at the same commit is reused. Long-lived processes bound memory, task and job lists are read in chunks, each MCP session uses one process, and code lookup runs in a short-lived child process.
  评审确认没有文件变化时跳过完整测试套件；未变化的失败作业不重复验证，同一提交已有通过结果时复用验证。长期运行进程限制内存占用，任务和作业列表分块读取；每个 MCP 会话使用一个进程，代码检索由短生命周期子进程完成。
- The interactive owner panel shows stuck tasks and quota sources and lets owners answer questions. External answers can be delivered to a session when a target is configured and the relay is running; replies can omit the board link. Questions that name pictures open the panel and require them; text-only clients get a text view, and pictures can be sent through Telegram.
  交互式所有者面板可显示停滞任务和额度来源，并允许所有者直接回答问题。外部回答在配置投递目标且 relay 正在运行时可投递至会话；回复可隐藏看板链接。提及图片的问题会打开面板并要求附图；文字客户端可查看文字版，图片也可发送到 Telegram。
- Capped logs retain the newest output and classify HTTP 524 separately from 401/403 authentication failures.
  日志截断保留最新输出，并正确区分 HTTP 524 网关错误与 401/403 认证失败。
- Answers owners give in controller sessions are recorded instead of being left only in chat.
  主控会话中记录所有者给出的回答，避免回答只保留在对话里。

## 0.1.0-alpha.54

- The board address now opens the new web console. The classic board moved to `/board/`; project, card and job links sent earlier still work.
- Fixed `continuity web pair` always failing in a normal terminal with "controller lease is not held by this owner": run in a terminal on the Continuity host, it no longer needs the controller token. Agents and scripts still do.
- On a first visit the console opens the project where work is running, not the first one in the list.
- The job history in a card opens the job timeline.

## 0.1.0-alpha.53

- Added the web console (`/console/`, shipped in the package): project switching, overview, board, graph and card details, in Chinese and English, light and dark, down to phone width.
- Added `continuity web pair`: a paired browser can add instructions, ask follow-ups, edit the todo list and answer or skip questions. Every write is previewed, confirmed and audited.
- `continuity_ask_owner` and `notify ask` accept an optional recommended option.
- An adapter can run its provider CLI on another SSH host with `worker configure --execution-host-json`.
- The board is faster on projects with many jobs: job lists answer from the last result and refresh in the background, the project list recomputes only changed projects, and large responses use gzip.
- The classic board fits phone screens and shows script errors instead of a blank page; `CONTINUITY_WEB_ACCESS_LOG=1` turns on an access log.

## 0.1.0-alpha.52

- Added the `writing` rule pack and a three-variant copy task marker for `copy`-domain cards.
- Added non-blocking final report writing-quality checks and `continuity report lint --file`, with warnings visible in cards, reports, CLI, MCP and the board.
- Added a machine-wide process limit so parallel test suites share `--host-slots` or `CONTINUITY_TEST_SLOTS`.
- Added `tools/run_tests_remote.py` to run a working tree on the least-loaded remote host and move to another host after a disconnect.
- Added an account-pool ledger that classifies subscription quota, rate-limit and capacity states by account for dispatch and board visibility.
- Added wake-delivery verdicts and an end-to-end relay test, recording delivery, failure and retry outcomes for controller continuation.
- Added a status-panel MCP App with live project, task, job-step and usage views.
- Added dispatch-friction diagnostics with more actionable errors for rule delivery, project registration and worker dispatch.
- Added controller takeover and lease safety handling with session takeover, secret redaction and concurrency controls.

## 0.1.0-alpha.51

- Fixed: brief MCP replies after a controller changes state end with the board link (it was only in the structured result, which the model does not read).

## 0.1.0-alpha.50

- Fixed: commit identity no longer changes a collaborator's commits or authorship. Only commits the job made on the card branch with a foreign committer are re-created; commits any other branch, remote-tracking branch or tag has stay as they are. `identity audit` marks commits already on a remote.

## 0.1.0-alpha.49

- Added `continuity web`, a live read-only web board (service, deep links, network allow-list); MCP replies after controller state changes carry `board_link`.
- The web board shows a job step timeline and usage (`/api/projects/<id>/jobs/<job>/timeline`).
- Added the stall sweep (owner channel every minute, or `worker sweep`): lost processes, long silences, long auto-resume waits, capacity reconnect loops; stopped jobs keep their quota signal in `quota report`.
- Added commit identity: `identity show/set/alias/audit`, worker environment, and re-creation of commits with another identity at job end.
- Added per-job usage and behaviour warnings (`worker usage`) and rule and document use (`rules usage`).
- Added the shared batch board (`--batch`, `board post/read`), model families with the `ui` domain preference, style anchors in task packets, the `humanize-code` rule pack and `lint-diff`.
- Fixed: Codex workers' MCP servers adopt the job variables, so amendments and board posts are delivered again; reservations of ended attempts are released automatically.

## 0.1.0-alpha.48

- One-step dispatch: `worker dispatch --title/--body` (and the MCP tool) creates the card first; new cards are queued.
- Dispatch creates the card worktree and applies `continuity-worktree.toml` from the integration branch (copy, link, setup); added `worktree create/recipe`.
- Added `worker amend`: requirements for a running worker, delivered with its next tool reply.
- Failed results carry the provider's error line; added the `provider-config` class.
- Rate limits, capacity errors and quota resets within 6 hours resume the same session automatically; background work still running at the end of a turn is awaited and resumed (`worker background-policy`).
- The task packet names the only executor; projects resolve from subdirectories, worktrees and MCP roots.
- Jobs record the model process id; `worker jobs` shows process liveness and the time since the last output.
- Claude native subagents become cards; the start packet flags stale handoffs and a missing wake target; `quota report` lists each model's last error; `rules lint` prints compiler-style lines.
- Dispatch performance: the code index loads once and the ledger and journal are not re-read (preview CPU 3.9 s → 0.9 s).
- Fixed: workers started through a wrapper script report and fetch back from the card worktree.
## 0.1.0-alpha.47

- Added `continuity check` and `check stats`: checks registered with `[[check]]` in `continuity-checks.toml` (diagnostics / regex / exit-code), one output format `path:line: error [id] message; fix; why`.
- Delivering for review (CLI and `continuity_report_final`) runs the related checks: observe adds them to the report, enforce refuses on errors (`failed_gate=diagnostics`); the dispatcher reruns them after the job.
- Rule metadata (class, domain, kind, enforced_by, source, evidence_at); an enforced rule must name a real check and is then not injected as text.
- `rules context --role --task` is the one delivery source; the controller start packet carries a pointer; over-budget rules are delivered and flagged `over_budget`.
- Added `rules lint`; `doctor` shows the rule finding counts.
- Fixed: a check that exits non-zero with unmatched output fails.

## 0.1.0-alpha.46

- The wake relay installs one service per project (`continuity-controller-wake-relay-<project>`), restarts it and reports `replaced`; a legacy unit for the same project is moved, one for another project is left alone.
- Relay locks and logs are per project; state-host claim and report calls wait briefly for each other.
- The `wake-relay setup` test is delivered by the running service (new `controller wake-relay test`) and reports `attention` when it is not.

## 0.1.0-alpha.45

- `notify configure --project all` follows every registered project; new projects get topics in topic mode.
- The wake relay starts at the event position recorded when the target was set instead of resending past job ends.
- Card and goal commands report `project_not_registered` for a project the current host does not know; archiving an archived card states when.
- The agy plugin's search server is renamed `search` for agy 1.5.25's tool-name length limit.

## 0.1.0-alpha.44

- Added `continuity board` (optional `tui` extra, Textual): each project's goal, milestone progress and cards; accept, close, reopen, prioritise, attach to milestones, archive and bulk-close as owner.
- Added `task close/reopen/archive/bulk-close` and `task list --archived`; archives are monthly JSONL with an index, archived dependencies count as ready; added MCP `continuity_task_close`.
- Added structured project goals and milestones (`continuity goal …`, `--milestone`, `goal import-master`); the controller start packet and worker prompts carry one goal line.
- MCP servers replace themselves in place when the installed version changes (POSIX), keeping the connection and session state and sending `notifications/tools/list_changed`.
- Added `rules retire`; shorter MCP instructions; ruff selects `PLW1514`.
- Fixed: `worker stop` waits for the supervisor to exit; zombie processes count as ended.

## 0.1.0-alpha.43

- Added a verification gate: `continuity-checks.toml` is read only from the integration ref; guarded checks a worker changed are recorded (`task update --accept-check-changes`); the dispatcher runs verify commands in the worker checkout as `dispatcher-observed` (`worker dispatch --verify`), and after failures at three commits another dispatch needs a person; reviews bind to the reviewed commit with a diff-triggered checklist; modes `off`/`observe` (default)/`enforce` (`context-set --verification-gate`, `task update --unverified-reason`).
- Added `worker stop`: SIGTERM, SIGKILL after 10 seconds; the job ends as `stopped`, is not retried and is not an empty round.
- Fixed: checkout observation for wrapper-launched executors (commit fetch-back failed silently), falling back to the card worktree only; the background supervisor starts with `-P`, independent of the caller's directory, and a supervisor exiting at start fails the dispatch (`runner_start`).
- The owner channel sends `.gif`/`.mp4` and names each refused attachment with the reason.
- Benchmark latency gates compare against a baseline from the same run; the wheel install test runs offline.

## 0.1.0-alpha.42

- Added `controller wake-relay setup`: one command inside the controller's T3 session reads `T3CODE_THREAD_ID`, checks the thread, registers the target on the state host, installs the relay service with the absolute `t3` path and sends one test message. The completion-hook docs point to it.
- `worker events --since head` starts at the present; an explicit cursor beyond the newest event is refused (`cursor_ahead`, with the head); a consumer cursor beyond a replaced change log continues from the head and reports `cursor_reset`; MCP `continuity_events_wait` matches.

## 0.1.0-alpha.41

- **Behavior change**: dispatch requires an isolated Git linked worktree by default; a card with none, with the project checkout or with a directory that is not a linked worktree is refused with the `git worktree add` command to run. Opt out with `collaboration context-set --worker-checkout-policy any-checkout`.
- Added `controller wake-target`/`wake-relay`: a job end only appends `controller.wake-requested`, and the relay delivers it through a durable cursor to the registered T3 thread or command, journaling delivered/failed with backoff retries; `--remote` runs on the controller host and `service install` keeps it running; the relay runs only its own `--t3-executable`, and command targets need `--allow-command-targets`.
- `worker events` gained `--consumer`, `--since` and `--wait`: a durable cursor, status changes only, nothing missed across restarts; a new consumer starts at the present and oversized batches arrive in pieces. MCP `continuity_events_wait` supports the same.
- Concurrency per channel and model: `worker configure --channel`, and `controller host-capacity` or the lease accept `channel:NAME=N` and `model:NAME=N`, counted across projects on the host. Quota pauses per account: `worker configure --account`; every executor of the account pauses and resumes at the reset time with the reason recorded.
- Empty rounds: two attempts in a row with no new commit, verification record or report evidence refuse the next resume; `--force --force-reason` overrides. Attempts stopped by quota, rate limits or gateways are not rounds.
- Runtime environment: jobs record the scheduling class, nice, ionice, cgroup, CAP_NET_ADMIN and namespace capability; cards declare `--requires`, dispatch warns or refuses, and a demotion after start is recorded.
- Worker commits are fetched into `refs/continuity/<task>/<job>` of the project repository and verified, and the card branch is fast-forwarded when safe; fetch only.
- A reply to an owner card's screenshot carries the card ID, message ID, title and caption and reaches the card's sender; GLM names the current generation and GLM Flash is its own family.

## 0.1.0-alpha.40

- Added the Antigravity CLI (`agy`) as a native executor next to Codex and Claude: `worker configure --provider antigravity` checks the model and records the efforts it offers, and dispatch lowers an effort above that range to the highest one; the worker runs in the card's worktree and resume continues the same agy conversation; `continuity agy inspect` reads the version, models, settings, hooks, skills and quota.
- agy quota is judged from use: `/usage` is read three times and the tightest window of the model's group kept; automatic model choice refreshes a missing or stale record on the spot and every finished agy run refreshes it; executors checked in one pass share one read; `quota tick` refreshes each executor through its own client.
- Added the agy plugin `continuity-plane` (collaboration skill, two MCP servers, lifecycle hooks) with `continuity agy install`/`status`: workspace by default, global or SSH bridge on request. agy has no compaction, subagent or session-end hook: every turn end saves the handoff and session start or the first call after resume restores it; post-tool reminders are injected before the next model call.
- Owner channel: `notify send`/`stage`/`action` from the command line land in the project topic; when Telegram refuses a request, the log names the method and reason.

## 0.1.0-alpha.39

- The owner channel uses the Telegram Bot API 9.4–10.4 display: buttons coloured by purpose, handled buttons greyed out with the choice kept, times in the owner's phone time zone, long text collapsed. Stage reports, completion digests, progress reports and alerts are rich messages (headings, tables, expandable sections) and fall back to the old format when refused; webhooks still get plain text.
- Added the `/panel` widget (pinned, per-project tabs, tap a task to open its card, refresh for fresh data) and a pinnable `/status` that refreshes in place every 5 minutes.
- Medium-risk approvals confirm in an ephemeral message only the owner sees; it decides nothing if it disappears or is cancelled. Forwarded replies get 👀 and then 👌 when read instead of a separate confirmation message.
- With topic mode on for the bot, each project gets its own topic; cards and reports are split by project, and a message in a topic goes to that project.
- Added `continuity storage register/report/gc`: register workspaces, scratch and worker-job directories per card; the report shows usage and free space per tier and lists unregistered directories with a suggested card; `gc` previews by default and `--apply` cleans only clean scratch of finished cards (Git worktrees through `git worktree remove`, keeping the branch) and trims the output log of finished jobs. This release manages the local machine only.

## 0.1.0-alpha.38

- Added the optional owner channel `continuity notify`: Telegram status, list and waiting views, buttons, action cards, stage summaries with measurements and screenshots, scheduled reports, follow-ups on any message, agent-defined buttons, approvals that can be granted in part, and alerts for failures, interruptions and rate limits with an hourly completion digest. Off by default.
- Added `continuity_ask_owner` (outside the default tool list, callable by name) and `notify ask/questions/answer`: questions persist, the first answer wins, the asker hears when one expires, and resume-on-answer questions wake the session.
- Added `notify bind` (one-time link, confirmed in the terminal), `notify unbind` and `notify service install/uninstall/status` (systemd user unit, launchd, Windows per-user login entry); one `serve` runs per host and logs to `owner-channel/serve.log` in the background.
- Added webhook notifications: the optional `continuity-plane[webhooks]` extra sends through Apprise to Feishu, DingTalk, WeCom, Lark, Slack, Discord, Teams, ntfy, Bark, e-mail and generic JSON; addresses stay in private files, and Telegram is not required.
- Hooks record `StopFailure` and quota-wait notifications (`session.stop-failed`, `session.quota-wait`) for the owner channel's alerts.
- Fixed native Windows failing to import the CLI since Alpha22 (`No module named 'fcntl'`) and an SQLite integer overflow when reading changes; the public CI gains a Windows job.

## 0.1.0-alpha.37

- Automatic fallback and manual handoff share one context (worktree, branch, HEAD, latest next_action, uncommitted changes, last report); dispatch refuses a fresh start on a card with a commit, session or report unless `--fresh` is given.
- After a failed card update, dispatch refuses to start unless `--ignore-failed-update` is given; every dispatch result shows the effective next_action and its age.
- The MCP dispatch preview no longer changes the card and returns `preview=true`. Content-policy refusals show the provider's message; review cards can opt in to moving to another model family.
- MCP worker launch can read the controller token from a server-side file (`CONTINUITY_CONTROLLER_TOKEN_FILE`).
- Fixed `worker queue run`, which could never start a worker since it was added (every request failed with `TypeError`); a queued retry on the same model continues its session.
- Errors state the field, actual size and limit; the `next_action` limit is 4096 bytes; `task update` gains `--dry-run`, and a missing `--actor` returns a structured error.
- MCP `continuity_task_add` accepts `exit_criterion` as a string or list and supports `body_file`. Review requests with Gitea down name the backend and the alternative; queue commands say whether a runner is consuming.
- Added update detection (at most every 24 hours, in the background, off with `CONTINUITY_UPDATE_CHECK=0`) and an explicit `continuity self-update`; `doctor` shows CLI, MCP and plugin version differences.
- MCP servers that detect an upgrade reply once and exit, so hosts reconnect to the new version.
- Fixed `collaboration reconcile` crashing without `--root`.
- `continuity_events_wait` returns each job outcome once; bridge configuration supports per-project `watch_projects`.

- Hook notices no longer follow a shared controller name: another project's events reach a session only through `CONTINUITY_WATCH_PROJECTS` or `session bind --role controller` for that session (the controller-lease rule is removed).
- Each job outcome is announced once: `attempt.finished` plus `job.*`, repeated rows and `job.lost` followed by `job.completed` collapse into the final outcome, across hook calls as well.
- `continuity_report_final` and the supervisor's attached report state branch, HEAD and the merge-base with the integration ref from the worktree, fill a missing branch/commit from it, and flag any value the worker reported (`branch`, `commit`, new `base`, or a "base …" claim in prose) that the worktree contradicts.

## 0.1.0-alpha.36

- MCP gains 14 first-class tools: `continuity_start`, `continuity_task_add/update/show/list`, `continuity_handoff_write/show`, `continuity_worker_dispatch/jobs/report`, `continuity_events_wait`, `continuity_progress`, `continuity_report_final` and `continuity_review_request`. Parameters are generated from the CLI definitions and calls share the CLI execution path and identity guard; `continuity_plan` keeps every operation.
- Both MCP servers return `instructions` from `initialize`; tool descriptions now say when to use each tool.
- Without `root`/`project_id`, tools use `CONTINUITY_PROJECT_ID`, then the project containing the working directory, then the only registered project; an ambiguous call lists the candidates.
- `continuity_task_add` requires a non-empty body; `continuity_worker_dispatch` previews by default and starts a background worker only with `launch=true`.
- `continuity_events_wait` waits for worker events across projects, keeps each member's read position on the server, and starts at the current tail instead of replaying history.
- Hook end notices name the next MCP call per event and cover `CONTINUITY_WATCH_PROJECTS` plus other projects whose controller lease this controller holds.
- PostToolUse reminds once when a shell `continuity` command has an MCP equivalent (at most 3 per session; `CONTINUITY_MCP_NUDGE=0` turns it off).
- Worker prompts, session-start hints and skills name MCP tools first with the CLI as fallback; prompts state project_id, task_id and assignee explicitly.
- Add `continuity observe adoption`: per-session counts of MCP versus CLI use and the operations still going through the shell. Hooks, MCP servers and the CLI entry record counts and operation names only; `CONTINUITY_ADOPTION_TELEMETRY=0` turns it off.
- Add `tools/run_agent_adoption_eval.py`, which compares versions with real Claude Code/Codex sessions in an isolated data root.
- `continuity worker wait` exits when a worker ends and can run as a host background task; `worker report` returns the first 2 KB, headings and total size by default.
- The post-compaction resume is a short text block; hook injections have a per-session budget (`CONTINUITY_HOOK_BUDGET_BYTES`, default 6 KB).
- Change reads seek through the existing changes index; the CLI imports modules on demand and builds only the subcommands used; `release_version` no longer hashes every source file at import.
- Code lookup: definitions first, qualified names, usages; C/C++ `using` aliases and `typedef` are indexed; new labelled set `benchmarks/code-locate` and `tools/run_code_locate_benchmark.py`.
- Local cards can revise body, title, objective, priority and exit criteria (revision and sha256 recorded); `task add` rejects an empty body; unfinished dependencies can be declared at creation.
- Added `worker handoff --to-model`, `--min-tier` / `--deny-model` and `worker configure --tier`; short 429s retry the same model first; new `review` mode; invalid choices list the valid values.
- Failure classification reads terminal error events only; "Your limit will reset at …" is parsed; `controller acquire --token` honours the token; a missing worktree fails before launch.
- New `attempt.retrying` and `job.completed/failed/interrupted/lost` events; reports state final or interim; runs whose process is gone become `lost` and release capacity; new `collaboration reconcile`; handoff plan limit 4 KB.
- Added `continuity-mcp --proxy ssh://HOST` (and `continuity-search-mcp`): cached tool list, reconnect, retry only read-only calls or calls with `operation_id`.
- Worker prompts put the fixed rules and usage first and the task last.
- The default MCP tool list omits the advanced State tools and the per-operation Todo/collaboration aliases (`CONTINUITY_MCP_TOOLSET=full` lists everything); `continuity_plan` takes the action as a string.
- Added `tools/measure_session_cache.py`, which reports prompt-cache hit rate and rebuilds per session.
- The README becomes a product page; the complete command, MCP tool and hook reference moves to `docs/commands.en.md`.

## 0.1.0-alpha.35

- Add cursor-based `worker events --follow`, `inbox wait` and unread count; completion, failure, rate limiting and blockage no longer depend on a monitoring time window.
- Synchronize running/terminal state, exit_code, finish time and observed cwd/HEAD across job.json, the worker index and result; heartbeats classify idle and ordinary build-lock waits.
- Skip history replay when no execution binding is running and reconcile active bindings only from their start cursor. Increase task-show default budget to 64 KiB and surface legacy body-text dependencies as migration hints.
- Add optional host-declared capacity, automatic cooldown expiry, project fallback policy, explicit reassignment after transient retry exhaustion and a non-blocking completion hook.
- Preserve assignee on queued status, add explicit --unassign, allow reason-recorded controller-lease reassignment and treat superseded as a terminal dependency.
- Add an opt-in canonical-repository PATH Git write guard, explicitly not a security sandbox. No default Git, account or provider configuration mutation.
- [Release notes and limits](docs/release-alpha35.md).

## 0.1.0-alpha.34

- HTTP 401/403, Cloudflare/proxy interception and gateway diagnostics no longer become content refusals from generic "policy" wording; explicit model-safety markers still take precedence.
- Legacy false labels can be reclassified from preserved evidence; when needed, a controller can use exact-job, reason-required `worker clear-policy-review`, recording an idempotent correction that permits same-thread resume.
- [Release notes](docs/release-alpha34.md).

## 0.1.0-alpha.33

- Dispatch and resume use an incremental safety index instead of repaging the full change log on every launch; one sequential backfill is followed by tail-only reads.
- Empty task bodies fail before policy-history and worker-directory work; oversized `batch-list` budgets are capped with a snapshot cursor.
- Controller lease diagnostics distinguish expiry, owner mismatch, missing tokens and project-scoped token mismatch.
- [Release notes and measurements](docs/release-alpha33.md).

## 0.1.0-alpha.32

- Bind reservations to host/boot fingerprints, inventory stale jobs and explicitly reconcile host-restart leftovers before capacity failure; clarify clear outcomes.
- Add local dependencies and dependency-ready filtering; local and Gitea task lists share a bounded paged envelope.
- Allow non-code decisions without a commit; expose dispatch-health pause reason, task/attempt and capacity scope.
- Remove full-history reads from ordinary event appends, reducing task add/update latency on large histories.
- [Release notes and MCP restart boundary](docs/release-alpha32.md).

## 0.1.0-alpha.31

- Inbox send message_id is optional and server-generated; explicit IDs remain idempotent under one CLI/MCP contract.
- MCP tool input failures return structuredContent, failed_gate, error_type and isError instead of leaking raw KeyError text.
- Inbox ack supports one ID, a bounded time cutoff or --all, followed by archive of acknowledged messages; handoff exposes the commands.
- Handoff root/project mismatch errors show requested and both registered identities; schema/argparse conditional fields gain contract regressions.
- [Release notes](docs/release-alpha31.md).

## 0.1.0-alpha.30

- Add a durable single-instance local worker queue with host pause, capacity/quota/cooldown gates, transient backoff requeue and explicit state; external filler scripts are no longer required.
- Prioritize pending decisions, blocked/failed attempts and report reconciliation in bounded handoff; clarify inbox unread/ack; distinguish assigned from running Todo cards and show blocker reasons.
- Classify usage limits as recoverable quota exhaustion, record known resets, pause the exact origin/model and repair recoverable legacy policy-review misclassifications.
- Add JSON batch/stdin task updates, explicit live/stale/unknown reservation diagnosis and project integration_base prompt delivery without merge authority.
- [Release notes and limits](docs/release-alpha30.md).

## 0.1.0-alpha.29

- Bounded controller start combines plan, next action, workflow profile, approved memory and repository knowledge; fast handoff no longer scans by default.
- Scoped memory, candidate native-note ingestion, explicit adoption/revocation, locked project profiles and human-reviewed knowledge export.
- Inbox archive, observed quota pause, reservation diagnosis and sequential JSON batch update.
- [Release notes and limits](docs/release-alpha29.md), [guide](docs/controller-memory.en.md).

## 0.1.0-alpha.28

- Accept existing member-local tea login aliases with spaces, colons, Unicode and leading hyphens, retaining exact origin binding and control-character rejection. No native login rename or credential transfer.
- [Release notes](docs/release-alpha28.md); Alpha27's collaboration/storage boundaries are unchanged.

## 0.1.0-alpha.27

- Native private Gitea Issue/PR backend through member-local tea; shared task CLI/MCP, without a Continuity server.
- Human claims, accepted handoffs, real reviewer requests, verified merges, explicit conflicts, ambiguous-write reconciliation and fully read sync-page ACK.
- Repository/global storage contract and safe default ignore file; no native token extraction, account migration or competing cached task authority.
- Read-time controller recovery reconciles reports/terminal attempts/unread inbox; automatic drafts, persistent consumers, task aliases and dispatch snapshot fencing.
- [Release notes and limits](docs/release-alpha27.md), [Gitea mode](docs/gitea-collaboration.en.md), [configuration](docs/collaboration-storage.en.md).

## 0.1.0-alpha.26

- Attach final worker reports after early card updates; preserve newer attempts, reassignment and manual status. Replay interrupted metadata writes.
- Separate stable MCP executor_id from connection/session identity. Card-projected Todo activation uses an explicit assignee and refuses unidentified activation or another executor's takeover.
- Supply complete hook commands from known context, deduplicate oversized-checklist advice and avoid a second automatic Todo for card-based work.
- Import/export source-index.tsv with stable keys, extra columns, atomic conflict rejection and candidate declarations. Never overwrite the repository index or imply sources were read.
- Route MCP lookup through an explicit exact-root SSH bridge mapping. Do not forward local cache/data paths, read native account data or expose arbitrary remote process administration.

## 0.1.0-alpha.25

- Forward dispatch/resume timeouts and provider effort; filter open-card Todo projections; accept OR event waits, atomic body-only updates and batch metrics.
- Add complete rule text export/mirror drift checks, bounded hash-bound code routes, project lessons, session/batch binding and prospective observed-token deltas.
- Separate authoritative integration refs from checkout HEAD; refresh structured controller handoffs before controller compaction and after batch records, shared across new sessions.
- Explicit project controller fencing, atomic dispatch reservations, host/profile/client-family slots and serialized controller run. Guarded ledger v4 blocks older dispatchers; arbitrary Git outside the tool is not intercepted.
- Observe native Claude subagent lifecycle without copying transcripts or inferring exit codes/success. Controlled hook tests do not prove natural live subagent coverage or longitudinal savings.
- Upgrade every participating CLI/MCP dispatcher before explicitly enabling controller fencing. Installation does not enable guarded ledger v4 automatically; reconnect existing MCP sessions after upgrade.
- Revalidate batch writes under the controller/ledger lock order; identical-record retries repair handoff projections. Fallback swaps reservations atomically and preserves finished results when lease/capacity prevents replacement. Late results cannot overwrite manual operation acknowledgements; compaction reports deferred shared-handoff refreshes without blocking local saves.

## 0.1.0-alpha.24

- Validate cards before spawning; project current-attempt finishes to review/blocked with late-result protection and durable outbox replay. Concurrent event cursors, pagination and quiet waits preserve undelivered events.
- Add dispatch/resume/report, durable report attachments, bounded same-thread transient recovery, actual-run balancing and cooldowns. Authentication failures, policy refusals and incomplete output do not trigger automatic provider switching.
- Project Todo from cards; add commit-bound structured verification, single-update merged, integration batches, source-bound decisions and generated status. Metadata does not authorize actual merging, pushing or deployment.
- Deliver global/project audience-scoped rules with versions, hashed attachments, complete exports, launch snapshots and affected-worker queries. Assemble prompts from cards/rules and keep primary-source references outside Git.
- Share planning entry points across CLI, MCP, help, Skills and hooks; provide brief retrieval, strict budgets, changed-only deduplicated notices and controller-scene recovery.
- Support explicit SSH hook/CLI endpoints and fix installed host-hook --config routing. Real owner-host Claude manual /compact passed; automatic-threshold and longitudinal business-session effects remain unverified.
- Ingest real host token/cache metadata in place; distinguish injection overhead, byte estimates and unknown prices. No universal savings or actual-cost claim.
- Enforce owning-host/profile routing and inspect persistent work storage without copying credentials, private configuration or native session stores. Public exports refuse nonempty destinations.
- Withdraw the native Claude automatic quota-query plan by maintainer decision; no quota polling service is enabled. Explicit records and approved handoffs remain. No external account-system integration.

## 0.1.0-alpha.23

- Share release identity across CLI and both MCP servers; replace stale alpha20 handshakes and detect package upgrades under live processes with an explicit restart hint, without restricting ordinary project work.

- Shared bounded session handoffs for Codex and Claude: save before compaction, quietly continue afterward, deduplicate recovery events and isolate sessions.
- Ship Claude manifest, MCP configuration and lifecycle hooks. `continuity-host-hook` uses the installed core interpreter for checkpoint create/verify.
- Include hook-injected bytes in signed net estimates by session/command; measure actual CLI brief/JSON output and report without a State profile.
- Carry executor preferences in task/Todo projections for routine, deep flexible, fast and capacity-blocked tasks. Explicit task preferences survive compaction.
- Balance suitable routine work across Sonnet/Sol/Grok/GLM least-planned-first and repair historical skew; purpose breaks ties. Reserve the Astra/Opus pool for hard work/adversarial review. Carry effort guidance across hosts; saves are atomic/idempotent and reads do not affect balancing.
- Add overridable scenario presets, congestion deprioritization and unavailable-model exclusions, with independent-split/handoff guidance and coupled-task safeguards. Suggestions neither dispatch nor block local work.
- Align the core, three Codex plugins and Claude plugin versions. Hosts remain responsible for enabling plugins and reloading running processes.

## 0.1.0-alpha.22

- Index C/C++/Objective-C functions, structs, enums, typedefs, macros and configuration keys; multi-term queries use AND semantics.
- Collaboration task list defaults to summaries with filters and byte budgets; add dispatched/completed/merged lifecycle and branch/commit/verification fields.
- Stale source or lease recovery is visibly marked `[STALE RECOVERY]` and starts with current-state inspection.
- Packets combine bounded in-flight cards and TodoQueue; add a fail-open host lifecycle bridge example.
- Record retrieval response bytes, estimated grep bytes and cache status locally; expose aggregates in observe reports.
- `continuity status --root ROOT` renders directly. Usage-driven provider handoff remains disabled.

## 0.1.0-alpha.21

- Add source-bound `work add`, `decision add` and `constraint add`: preview by default, explicit State MCP/CAS apply, refreshed checkpoint/projection and idempotent replay.
- Allow assignee changes through task update; count active cards per lane, support child identities and fix locking across atomic document replacement.
- Resolve mixed-language, spaced, full-width and case-folded aliases without partial Latin identifier matches.
- Add durable CLI/MCP inbox delivery/acknowledgement and bounded packet/hook hints, without forced host wake-up or writer takeover.
- Return concise structured diagnostics for expected CLI errors, support direct status rendering, and document running-client MCP reload/tool-visibility checks.
- Align the core package and all three Codex plugins. The HTML prototype is excluded. No unmeasured token-saving claims are made.

[中文](CHANGELOG.md)

## 0.1.0-alpha.20

- Long-command progress guidance is silent by default, so successful tools do not trigger periodic interim reports.
- Added concise technical Chinese/STE100-style output rules as a report renderer, not a resident skill or execution gate.

## 0.1.0-alpha.19

- MASTER plan routing is now bound into TodoQueue; an old Work no longer overrides the current plan order.
- A changed plan hash marks the queue for reconciliation while preserving completed evidence and real blockers.
- Added read-only `continuity plan inspect` for the current MASTER path, hash, and bounded section excerpt.

## 0.1.0-alpha.18

- Exposed `continuity_todo_compile/list/complete/block` over MCP so an Agent can advance the ordered queue directly.
- TodoQueue tools write only the project sidecar; they do not write State/SQLite or grant external-effect authority.

## 0.1.0-alpha.17

- Added an intent TodoQueue that decomposes multi-item user requests, persists them locally,
  advances them in order, and switches to the next item after completion.
- The queue is a project sidecar: it does not write SQLite or grant claim, completion, or external-effect authority; read-only State does not stop ordinary code/tests.
- UserPromptSubmit injects the current todo and exact completion command; the Stop hook continues while the queue remains active.

## 0.1.0-alpha.16

- Added a guarded Stop hook that creates one continuation when explicit execution intent,
  fresh writable State, an active Work, and a resumable next action are all present.
- Stale or read-only State, root mismatches, open blockers, and Stop re-entry remain silent to
  prevent loops and accidental continuation in the wrong repository.
- Added lifecycle tests for continuation, re-entry protection, and stale/read-only no-op behavior.

## 0.1.0-alpha.15

- Improved continuity_work_activate validation errors with missing fields, unknown fields,
  standard/delivery conflicts, and expected-head format diagnostics.
- Queued task packets now explicitly say they cannot replace authoritative Work; older Sessions
  receive one compatibility hint even when the new MCP tool is not visible.

## 0.1.0-alpha.14

- Added a provider-neutral collaboration ledger with project registration, task cards, temporary
  assignees, ready-for-review, and a read-only effect request queue. Collaboration metadata grants
  no completion, push, merge, or deployment authority; local work continues when it is damaged.
- Added global/project vocabulary memory and bounded collaboration packets. Project aliases override
  global aliases, plaintext secrets are rejected, and the Codex UserPromptSubmit hook injects a small
  packet only once when a task or vocabulary entry matches.
- Added report-only skills-audit and worktree-inventory commands for metadata budgets, duplicate
  or malformed skills, dirty worktrees, and cleanup candidates. They never edit host configuration or
  delete Git objects.
- Doctor now reports collaboration ledger health separately from State and packet health. Collaboration
  degradation never turns a project read-only.
- Added the read-only continuity_collaboration_packet MCP tool for Codex and other clients
  to consume the same bounded task and vocabulary packet.

## 0.1.0-alpha.13

- The development installer limits edits to Continuity integration fields and uses read-only
  fingerprints to protect provider credentials, auth files, models, routing, and independent profiles.
  Common snippets reject authentication data; concurrent changes never trigger whole-file rollback.
  This installer is not a business-command gate. The native probe verifies actual plugin trust and
  waits for the compaction turn to finish before continuing.
- Added independent advisory pre/post tool hooks. Ordinary successes use `1/16` sampling; failures,
  recognized effects, and Continuity MCP calls retain observations. This entry cannot access State,
  run Git, rewrite input, or reject commands, even with a leftover `strict` environment setting.
  Records contain no commands, source code, or response bodies.
- If the compact recovery entry is missed, the next tool gets one retrieval hint of at most `1 KiB`;
  if a user message arrives first, it attempts current resume once. Markers are Session/project
  scoped, expire after 10 minutes, and are atomically consumed or cleared after delivery. Failure
  continues ordinary work without reinstalling plugins, editing Codex configuration, or reviving
  unverified Work.
- Doctor matches observations to the requested project and distinguishes successful recovery from
  degraded guidance; installation alone is not proof of adoption.
- The advisory script works with the released alpha12 launcher without requiring a new CLI argument.
  Observations follow explicit working directories, free-text labels are bounded, and unverified
  checkpoints or expired leases cannot inject an active Work into context.
- Added a native-host probe that checks hook discovery before invoking real compaction. Untrusted or
  unloaded hooks do not count as adoption. Actual host windows and configured limits are recorded
  separately, and cache hits are not treated as token savings.
- The hook launcher now falls back from a deleted plugin-cache path to the current `PLUGIN_ROOT`.
  With no usable script it exits quietly, so stale caches do not turn ordinary operations into tool
  errors or cause an untrusted version to be loaded.
- The installer now detects Codex configuration takeover by cc-switch and returns `deferred` before
  any write. It never races provider projection or reports a transient marketplace, hook, or MCP
  write as persistently active.
- A fully uninstalled cc-switch is now a supported machine state, while partial leftovers remain
  fail-closed. OpenCodex-managed Codex config/catalog and stable systemd/basic-auth surfaces are
  covered by process-keyed HMAC fingerprints; concurrent drift aborts the Continuity installation.
- Clarified retrieval fallback guidance: use CLI for an unavailable tool and narrow search after a
  successful empty lookup. MCP metadata labels empty results while preserving receipt hashes and
  byte accounting. This does not establish host tool visibility or real-task acceptance.
- Fixed a live-handle adoption gap for long tests and builds: when advisory `PostToolUse` sees a
  still-running shell `session_id`, it emits one `write_stdin` polling hint before new reads or
  progress reports. It does not call State, acquire a claim, or block commands; completed commands
  remain silent.
- Doctor now resolves the plugin selected by the marketplace and validates all six hook commands,
  script entrypoints, no-op stubs, package version, the 80% active-lease warning, and resume packet
  size. A stale cache can no longer be reported as ready. The interaction cursor preserves explicit
  continue/execute/finish requests as continuations while only information requests answer in place;
  PostCompact only verifies the canary, leaving one recovery injection at compact SessionStart.
- Migration note: a `remain-read-only` state written by an old version requires one controlled reclaim
  event before it recovers; the new version no longer produces that default wait state. Projects with
  no legacy State need no extra migration command.

### Installation


~~~bash
python -m pip install --upgrade continuity-plane==0.1.0a13
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.13
codex plugin add continuity-plane@continuity-plane
codex plugin add continuity-plane-search@continuity-plane
codex plugin add continuity-plane-state@continuity-plane
~~~

Start a new Session after installation so the new manifest, MCP tool table, and hook hashes load.

## 0.1.0-alpha.12

### Changes Since 0.1.0-alpha.11

- Integrated idle source rebinding, checkpoint-bound source/evidence validation, and compaction
  recovery fixes. When a source changes, recovery reports the exact gate instead of silently
  injecting an old Work into the current Session.
- Added the `continuity-codex-hook` entry point. Hooks reuse the installed Python runtime and no
  longer depend on stale cache paths or platform-specific `python3`/`py -3` aliases.
- Replanning unchanged canonical bytes now creates current attach evidence. A fully bound delivery
  Work can use controlled rebinding only after source, workspace, predecessor, expected ref, and
  effect checks pass.
- Large-repository startup checks read Git file lists in bounded chunks, reducing hook peak memory
  and context input. `SessionStart(source=compact)` continues to use a bounded packet without
  reinjecting the full history.
- Retained alpha11's zero-blocking core, optional search/State MCP profiles, incremental index,
  non-blocking checkpoint lifecycle, and atomic Work transition. Ordinary edits, builds, tests, and
  reads continue when State writes are temporarily unavailable.

### Verification And Boundaries

- Focused recovery, activation, MCP binding, plugin, and public-build tests pass `91/91`; the public
  mirror contains `148` files, public tests pass `52/52`, and privacy/dependency/repository checks
  pass.
- Alpha12 is published to PyPI and GitHub Releases. Current matched A/B runs do not meet the uniform
  `30%` input-token gate, so no universal token-savings claim is made.

### Installation

```bash
python -m pip install --upgrade continuity-plane==0.1.0a12
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.12
codex plugin add continuity-plane@continuity-plane
codex plugin add continuity-plane-search@continuity-plane
codex plugin add continuity-plane-state@continuity-plane
```

Start a new Session after installing the plugins so the new manifest, MCP tool list, and hook hashes
are loaded.

## 0.1.0-alpha.11

### Changes Since 0.1.0-alpha.10

- Ordinary code edits, builds, tests, and reads now continue when Continuity State writes are
  temporarily unavailable. MCP results scope the condition with
  `read_only_scope=continuity-state`, `ordinary_project_work_allowed=true`, and
  `project_next_action=continue-ordinary-project-work`; generated STATUS no longer presents the
  whole Session as read-only.
- The lifecycle adapter no longer injects an old Work when a claim expires, canonical sources are
  stale, or a projection lags. Startup, compaction, and adapter failures remain non-blocking. The
  core still registers only `SessionStart`, `PreCompact`, and `PostCompact`, with no command hook.
- `continuity init` now creates a proposal, genesis Event, and verified checkpoint as one retryable
  initialization boundary. A checkpoint publication failure removes only that attempt's files, and
  legacy revision-0 projects remain attachable.
- Added a repository-isolated incremental code index over Git-tracked files. It reuses unchanged
  files and returns only path, line, symbol, and file-hash references. The optional search plugin
  exposes one `continuity_context_lookup` MCP tool without loading a Skill or creating State binding.
- The State plugin is MCP-only, so installing it no longer makes ordinary questions load a State
  Skill or call inspect. `continuity doctor` now verifies State MCP and Search MCP adoption
  independently.
- Fixed the public wheel to install the `continuity-search-mcp` entry point. PyPI installations and
  local development builds now expose the same search-plugin command contract.

### Verification And Boundaries

- The full suite passes `2037/2037`, with `31` environment skips. The affected surface passes
  `134/134`; the 142-file public build, repository verifier, privacy scan, real init/inspect, and
  stale-State MCP smoke all pass.
- Existing matched A/B input-token reductions remain below the `30%` target. Alpha.11 makes no
  universal token-savings claim and does not treat cache hits as proof of lower context cost.
- Under the official Codex plugin loading model, new tools become available in a new Session after
  installation. An already-running Session must start a new Session to reliably load the alpha.11
  plugin manifest and MCP tool list.

### Installation

```bash
python -m pip install --upgrade continuity-plane==0.1.0a11
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.11
codex plugin add continuity-plane@continuity-plane
```

Install `continuity-plane-search` for large-repository lookup and
`continuity-plane-state` only for explicit State operations. Start a new Session after upgrading.

## 0.1.0-alpha.10

### Changes Since 0.1.0-alpha.9

- Split the Codex integration into a lightweight core, an optional bounded-search profile, and
  an optional State MCP profile. The core registers only `SessionStart`, `PreCompact`, and
  `PostCompact`; it registers no `PreToolUse`, `PostToolUse`, or command-effect gate.
- The core now defaults to non-blocking `auto`: it creates a checkpoint before compaction and
  verifies a canary afterward. Recovery failures, stale sources, and unavailable State adapters
  are recorded and normal development continues without making the business Session read-only.
- Compaction recovery uses Codex native continuation instead of reinjecting a full Execution
  Packet after automatic compaction, reducing model-visible recovery input and repeated answers.
- Added `continuity context search`, a bounded current-worktree search with a complete JSON receipt
  bound to the Git revision, file hash, line hash, and output budget. Automatic Skill adoption still
  requires a project/task matched evidence gate.
- Added streaming sanitized provider JSONL observation and matched A/B comparison tools covering
  input/output tokens, tool output, Skill/governance reads, compaction chains, and repeated answers;
  raw transcripts never enter Git.

### Verification And Boundaries

- Core profile, State MCP, lifecycle, and public-builder focused tests pass; three repositories
  reached the shell for `6/6` no-effect probes, with zero command-effect gates.
- Two real matched A/B profiles each have `3+3` samples: median input tokens decreased `12.14%`
  and `2.36%`; median output tokens decreased `28.84%` and `13.70%`; tool output decreased
  `41.46%` for one profile and increased `2.62%` for the other. Both consistency veto counts are
  `0`, but the `>=30%` input gate did not pass, so alpha.10 makes no universal token-savings claim.
- Alpha.10 remains a prerelease. Natural `1M/900K` long-session compaction interval, recovery-read,
  and accepted-Work results remain under long-running measurement; the Docmost connector, Obsidian
  Canvas/Bases, and shared-strong deployment remain planned capabilities.

### Installation

Core package:

```bash
python -m pip install continuity-plane==0.1.0a10
```

Codex plugin:

```bash
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.10
codex plugin add continuity-plane@continuity-plane
```

Install `continuity-plane-search` separately for large-repository lookup and
`continuity-plane-state` only when explicit State MCP tools are needed. Start a new Session after
installing or upgrading the plugin.

## 0.1.0-alpha.9

### Changes Since 0.1.0-alpha.8

- One Codex Session can explicitly bind multiple independent project roots. The
  MCP server no longer pre-binds from `cwd`; each successful
  `continuity_resume(root=...)` adds a project and switches the active root.
  Claims, checkpoints, revisions, and effect permissions remain isolated per
  project.
- Once a Session binding exists, an unbound root, missing profile, profile-digest
  mismatch, or corrupt binding is rejected before any CLI/State write. The
  terminal `cwd` cannot override an explicit project identity.
- A governance root and external delivery workspace can be used alternately in
  one Session. The external repository remains constrained by its workspace
  registry, repository digest, expected HEAD/ref, and `repo://` scope.
- The packaged MCP and Codex plugin multi-root contracts are synchronized. The
  handshake reports the alpha.8 protocol line, and legacy single-root migration
  plus multi-root profile-integrity checks are covered.

### Verification And Boundaries

- MCP binding, plugin lifecycle, root switching, unbound-write rejection, and
  strict-schema focused tests pass `46/46`; ruff checks pass.
- Explicit dual-project resume for two independent governance roots succeeds
  while the process runs from an unrelated workspace cwd; project identity is
  selected by the requested root, with no product-repository changes or direct
  SQLite writes.
- Alpha.9 remains a prerelease. Automatic cross-project Work merging, a
  cross-device unique claim, and cross-project token A/B remain governed by the
  selected runtime profile and later acceptance gates.

### Installation

Core package:

```bash
python -m pip install continuity-plane==0.1.0a9
```

Codex plugin:

```bash
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.9
codex plugin add continuity-plane@continuity-plane
```

Start a new Session after installing or upgrading the plugin. In a multi-project
Session, explicitly call `continuity_resume(root=...)` before working in each
project.

## 0.1.0-alpha.8

### Changes Since 0.1.0-alpha.7

- The public tag-tree delta from `v0.1.0-alpha.7` is `22` files (`2` added and
  `20` modified; `+2,081/-166` lines). The complete alpha.1 capability list remains
  in the alpha.7 audit and alpha.1 entry below; the bullets here are only the
  user-visible additions in alpha.8.

- Added the `continuity autorun` CLI and `continuity_autorun` MCP tool. After a
  verified checkpoint and valid permissions, the same Session re-enters its
  current Work. A local idempotency record prevents duplicate State Events for
  one checkpoint; leases are heartbeated near expiry and reclaimed with a new
  claim after expiry.
- MCP/plugin transient `transport closed`, connection-reset, and timeout errors
  retry on the same project root and return an explicit `failed_gate` when the
  retry budget is exhausted.
- Successor activation after `attach refresh` can atomically bind the new
  canonical source evidence in the same State Event instead of rejecting an
  evidence ID that has not yet entered State.
- Effect intent resources now distinguish provider, host, repository, worktree,
  and branch. Sessions on one resource remain mutually exclusive while different
  repositories cannot block one another.
- The public wheel now installs both `continuity` and `continuity-mcp`, so the
  Codex plugin MCP entry does not depend on a manually placed host script.
- A source-control push, PR, merge, or release scope now covers its required local
  commit prerequisite without granting any unrelated external effect.
- Read-only queries such as `git tag --list` and `gh release view` no longer enter
  the effect gate.
- Sequential effects from one Session no longer conflict with each other; other
  Sessions remain fenced by the repository-level intent.

### Verification And Boundaries

- Control-plane, MCP binding, plugin lifecycle, activation, and autorun focused
  tests passed `61/61`.
- A sanitized live snapshot returned `continued → already-continued` in one MCP
  Session; the repeated call created no State Event, while the project state and
  its unpassed external blocker were preserved.
- Public smoke/contracts/benchmark `5/5`, wheel/sdist `twine check`, public
  privacy scan, Linux/macOS/Windows installation matrix, and repository
  verification passed.
- Alpha.8 remains a prerelease. The Docmost connector, Obsidian Canvas/Bases,
  one-command shared-strong deployment, and cross-project matched token A/B do
  not constitute completion claims.

### Installation

Core package:

```bash
python -m pip install continuity-plane==0.1.0a8
```

Codex plugin:

```bash
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.8
codex plugin add continuity-plane@continuity-plane
```

Start a new Session after installing or upgrading the plugin. The core package
works alone; plugin state changes can only be submitted through controlled State
MCP tools.

## 0.1.0-alpha.7

### Audit Scope

- The public tag-tree diff from `v0.1.0-alpha.1` to `v0.1.0-alpha.7` contains
  `28` files: `16` added, `12` modified, and `+10,282/-94` lines.
- The corresponding development source from the alpha.1 candidate boundary to
  the alpha.7 tag source contains `27` commits. Their user-visible results are
  grouped below as installation and release, existing-project attachment, state
  and Work lifecycle, host integration, delivery gates, and documentation governance.
- The public repository is a sanitized release projection, so tag history may
  not form one linear chain. Immutable tag trees, release artifacts, and test
  results are the authority for the functional delta; commit count is not used
  as feature evidence.

### Local Runtime And CLI

- The default `local-embedded` profile keeps SQLite inside the project and
  requires no PostgreSQL, container runtime, Docmost, or network service.
- The public CLI adds the `status`, `attach`, `resume`, `checkpoint`, `work`,
  `export`, `import`, and `rollback` lifecycles.
- `attach plan/refresh/approve` imports an existing canonical MASTER/STATUS with
  source hashes, evidence, and idempotent approval; a changed source rejects a
  stale proposal.
- Local state-bundle export/import/rollback is implemented and tested for tamper
  rejection, atomic replacement, and lossless rollback. One-command cross-adapter
  profile switching is still unavailable.
- Current-only STATUS projections, bounded resume packets, immutable checkpoints,
  and sticky route application preserve the active Work, first action, return
  point, effect watermark, and acknowledged input.
- Work completion, dependency suspend/return transition, idle successor
  activation, and claim heartbeat/reclaim refresh and verify a checkpoint at one
  revisioned boundary without leaving a partial state on failure.

### Project Roots, Collaboration, And Delivery Gates

- Git common-dir binding resolves the main checkout and sibling worktrees to one
  project state instead of allowing a side Session to use another `.continuity/`.
- An active owner can atomically rebind evidence after a legitimate canonical
  source change only after actor, claim, lease, scope, and checkpoint validation.
- Delivery activation binds the source, predecessor Work, implementation evidence,
  expected Git head/ref, pending worktree delta, and exact effect set.
- Push, PR, merge, deploy, remote install, and package publication are checked for
  an active Work, claim, lease, fresh source, verified checkpoint, and scope before
  the shell action runs.
- Local `rsync` is no longer classified as a remote operation; transfers with a
  remote endpoint remain gated.

### Codex Plugin

- Added a public marketplace and plugin bundle with project-root discovery,
  bounded state injection, lifecycle checkpoints, state tools, and effect preflight.
- A new Session displays one project and authoritative revision receipt without
  exposing the complete Work, packet, or raw conversation.
- The plugin never writes the database directly. A write can only use State MCP
  tools guarded by authorization, revision/CAS, validators, claims, and checkpoints.

### Distribution, Documentation, And Verification

- Added bilingual README, usage, architecture, configuration, API, use-case,
  benchmark, large-project view, visual-product, contribution, security, branding,
  and third-party documentation.
- The release compiler emits the Python wheel, source archive, Codex plugin
  marketplace, `SHA256SUMS`, neutral templates, and privacy-scanned public history.
- Public smoke/contracts/benchmark passed `5/5`; wheel and sdist passed `twine
  check`; the public privacy scan reported `0` violations. The Linux, macOS, and
  Windows install/verify/uninstall matrix remains `18/18`.
- Benchmarks remain matched-scenario and sanitized-fixture results. Real-session
  token use, window utilization, and Work completed per compaction do not yet
  establish one universal savings rate.
- The complete Docmost connector, Obsidian Canvas/Bases, provider-neutral Context
  Health export, and one-command shared-strong deployment are not in alpha.7.

### Upgrading From Alpha.1

1. Back up the complete `.continuity/` directory.
2. Install `continuity-plane==0.1.0a7`.
3. Run `continuity verify --root .` and `continuity doctor --root .`.
4. For an existing canonical MASTER/STATUS, use `attach plan` and `attach approve`
   instead of replacing the project files with generated templates.
5. The Codex plugin is optional and new in alpha.7; core-only projects can continue
   without it.

### Installation

Core package:

```bash
python -m pip install continuity-plane==0.1.0a7
```

Codex plugin:

```bash
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.7
codex plugin add continuity-plane@continuity-plane
```

Start a new Session after installing or upgrading the plugin. The core package works alone;
plugin state changes can only be submitted through controlled State MCP tools.

## 0.1.0-alpha.1

- Published the initial public identity as Continuity Plane.
- Licensed the project under Apache-2.0 with NOTICE and third-party notices.
- Added optional brand guidance and a static `Managed with Continuity Plane` badge.
- Added local-embedded project initialization and verification CLI.
- Added revisioned state, append-only events, claims, checkpoints, and replay gates.
- Added bounded Execution Packets, Skill selection, evidence lineage, and retrieval receipts.
- Added collaboration claims, notifications, handoffs, and unattended local workflows.
- Added measured reference benchmarks and a privacy-gated public release builder.
- Published `continuity-plane==0.1.0a1` on PyPI.
- Passed install, verify, and uninstall probes on Linux, macOS, and Windows;
  local state-bundle export/import/rollback was not available in alpha.1.
