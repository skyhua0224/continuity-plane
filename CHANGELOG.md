# 变更记录

采用者入口：[部署](docs/deployment.md) · [近期版本说明](docs/releases.md) · [当前能力与已知限制](docs/validation.md)。历史条目保留当时范围，不把新版效果倒写到旧包。GitHub 分类统一为普通 Release，alpha 版本号保留。

[English](CHANGELOG.en.md)

## 0.1.0-alpha.56

- **行为变化：** 执行者正常退出不再等于提交评审。须调用 `continuity_report_final` 或 `continuity_review_request`，或把卡片改为 `ready-for-review`；否则卡片保持 `active` 并提示主控。
  **Changed:** a worker that exits normally no longer counts as submitted. It must call `continuity_report_final` or `continuity_review_request`, or set the card to `ready-for-review`; otherwise the card stays `active` and the controller is told.
- **行为变化：** 执行者和评审者用 `continuity_ask_owner` 提的问题默认先交给主控，不直接打扰所有者。用 `context-set --worker-owner-questions off` 恢复直接提问。
  **Changed:** questions that workers and reviewers ask with `continuity_ask_owner` go to the controller first. Use `context-set --worker-owner-questions off` to let them ask the owner directly.
- **行为变化：** 只有评审卡自动带评审要求，包括 `review` 卡和 `continuity_review_request` 开的卡；其他 `scout` 卡只收到自己的任务内容。
  **Changed:** only cards that review something receive the review instruction automatically: `review` cards and those opened by `continuity_review_request`. Other `scout` cards get just their own task.
- 项目记忆：主控用 `continuity_remember` 或 `continuity memory project` 记录、查询和取代所有者的决定，会话开始和压缩后看到不超过 2.5 KB 的摘要；附带整理稿导入器。主控的工具清单增加约 0.9 KB，执行者不列出该工具。
  Project memory: controllers record, look up and replace the owner's decisions with `continuity_remember` or `continuity memory project`, see a summary of at most 2.5 KB at start and after compaction, and can import a curated list. The controller tool list grows by about 0.9 KB; workers are not listed the tool.
- 项目记忆搜索：`continuity memory project search` 同时查找决定、面板回答和已保存的所有者消息，仍有效的决定排在前面。
  Project memory search: `continuity memory project search` looks through decisions, panel answers and stored owner messages, with decisions still in force first.
- 可按项目保存所有者在主控会话里输入的消息（`continuity memory project capture --on`）。默认关闭；保存前遮盖识别出的密码和令牌。遮盖按规则识别，不能保证找出每一个。
  A project can store the messages its owner types into controller sessions (`continuity memory project capture --on`). Off by default; recognised passwords and tokens are masked before storage. Masking works by rules and cannot promise to find every one.
- 聊天里的交互式回答：主控用 `continuity_present_answer_ui` 显示表格、图表、对比和表单，所有者可直接回答问题、修改卡片或让主控开始下一轮。每个按钮旁写明将执行的操作；页面 24 小时后失效。宿主须支持 MCP Apps，否则显示文字。
  Interactive answers in chat: controllers use `continuity_present_answer_ui` to show tables, charts, comparisons and forms, where the owner can answer a question, edit a card or start the next round. Every button states what it will do; a page expires after 24 hours. The host must support MCP Apps, otherwise text is shown.
- 状态面板在对话回合之间可继续刷新（需配置宿主能访问的 HTTPS 看板地址），并显示卡片的收尾结果。
  The status panel can keep refreshing between turns (needs an HTTPS board address the host can reach) and shows how each card closed.
- 作业记录停止原因和实际回答的模型；模型拒绝回答时不算完成。
  Jobs record why they stopped and which model answered; a refusal does not count as completion.
- `worker verify` 在作业自己的工作树里重跑收尾检查，`worker verify-stop` 停止正在运行的检查。
  `worker verify` repeats the closing checks in the job's own worktree; `worker verify-stop` stops a running check.
- 派发会提示没有进入任务分支的提交，避免成果留在别处。
  Dispatch reports commits that never reached the task branch, so work is not left behind.
- 项目可开启 `worker external-wait`：执行者只是在等队列续跑时不唤醒主控；漏登记、失败、等待过久，以及本卡有主控未读消息时仍唤醒。`--activated-pattern` 可识别队列激活后改写的行，再保留最多 30 分钟。默认关闭。
  Projects can enable `worker external-wait`: a job end that only waits for a queued resume does not wake the controller; missing registration, failure, overlong waits and unread messages to the controller about the card still do. `--activated-pattern` recognises the line a queue rewrites on activation and keeps the hold up to 30 more minutes. Off by default.
- 防误杀（worker kill guard）：可让 Linux 子控只能结束自己启动的进程，需要 Landlock ABI 6。默认关闭；按任务卡、项目、环境变量的顺序决定。开启后 `sudo` 等提权程序失效，也读不到其他进程的部分信息；经 `ssh` 转到另一台机器的命令不受保护。
  Worker kill guard: Linux workers can be limited to ending only the processes they started; needs Landlock ABI 6. Off by default; the card, then the project, then the environment variable decide. When on, `sudo` and similar helpers stop working and some details of other processes cannot be read; commands sent to another machine over `ssh` are not covered.
- 可为每个作业限制内存（`context-set --worker-memory-max` 等，使用 systemd）。systemd 不可用时照常运行并记录；因内存超限结束的作业单独分类。
  Each job can have a memory limit (`context-set --worker-memory-max` and related options, through systemd). Without systemd the job runs as before and this is recorded; jobs ended by the limit have their own failure class.
- `continuity storage remote-gc` 预览执行主机上已用完的 Git 工作树，加 `--apply` 才移除。有未提交改动、未保存提交、占用进程或未关闭卡片的工作树一律保留。
  `continuity storage remote-gc` previews finished Git worktrees on an execution host and removes them only with `--apply`. Worktrees with uncommitted changes, unsaved commits, a running process or an open card are always kept.
- 完整性扫描标出提交里删除、跳过或放宽测试的改动，只提醒不拦截；`context-set --integrity-scan-mode off` 可关闭。
  The integrity scan marks commits that delete, skip or loosen tests. It only warns; turn it off with `context-set --integrity-scan-mode off`.
- 控制者令牌可用 `--controller-token-file` 从私有文件读取，不再出现在命令行和远程命令里。
  Controller tokens can be read from a private file with `--controller-token-file`, so they no longer appear in command lines or remote commands.
- 修复唤醒：每次唤醒只送达一次，合并重复唤醒，不再丢失；所有者的回答单独送达。同一个回答不再由通知通道和唤醒中继各送一次，会话自己记录的回答也不再通知它自己。
  Fixed wake delivery: each wake arrives once, repeated wakes are merged and none are dropped; owner answers are delivered on their own. The owner channel and the wake relay no longer both send the same answer, and a session is not woken by an answer it recorded itself.
- 修复收件箱：消息很多时可直接列出，不必先读入全部内容；按收件人保留，已确认的消息归档。
  Fixed the inbox: large inboxes are listed without reading every message first; messages are kept per recipient and acknowledged mail is archived.
- 修复收尾检查：同一时间只运行一套，低内存时等待；改动文件很多时不再卡住；只复用完全相同且已通过的检查。
  Fixed closing checks: one suite runs at a time and waits when memory is low; a long list of changed files no longer blocks it; only an identical check that passed is reused.
- 修复所有者回答的归属：主控代答会标明，不会记成所有者本人的回答。
  Fixed who answered: an answer given by the controller is marked as such and never recorded as the owner's.
- 修复终端看板：终端断开后自动退出。
  Fixed the terminal board: it exits when its terminal is gone.
- 修复安装备份：只备份状态文件，大小限制在 1 GiB 以内，不复制整个数据目录。
  Fixed the install backup: it contains state files only, stays under 1 GiB and never copies the whole data directory.

## 0.1.0-alpha.55

- 修复：主控记忆按 `record_id` 去重，获批私有记录优先于同 ID 的共享副本；带来源绑定的共享副本在来源成员的私有记录撤销、过期、撤回同意或改写后停止注入，但其他成员仍可接收已评审的仓库副本。旧版无绑定字段的共享副本继续按仓库数据读取。
  Fixed: controller memory deduplicates by `record_id`, with an approved private record taking precedence over a shared copy with the same ID. A bound shared copy stops for its source member after private revocation, expiry, consent withdrawal or rewrite, while other members may still receive the reviewed repository copy. Older unbound copies remain repository data.
- 修复：记忆的审批和撤销以会话的 `CONTINUITY_ASSIGNEE` 为准，未设置时使用成员身份；`channel` 和会话 ID 只提供记录信息。执行者和评审者不能读取成员私有记忆；`--public-only` 会跳过调用者自己的带绑定共享副本，但仍读取其他成员的副本。记忆与项目状态（State）审计分离。
  Fixed: memory decisions use the session's `CONTINUITY_ASSIGNEE`, or the member when it is unset; `channel` and session ID are informational. Workers and reviewers cannot read member-private memory. `--public-only` skips the caller's bound shared copies while retaining other members' copies. Memory is separate from the project State audit.
- 上游失败会标明来源；某个渠道连续失败时会暂停派发。
  Upstream failures identify their source; repeated failures pause dispatch for the affected channel.
- 作业用量按实际处理请求的服务提供方和模型记录；每个作业使用独立临时目录，结束后保留 7 天再清理。
  Job usage records the provider and model that served each request; each job has a separate temporary directory, retained for seven days after it ends.
- 额度报告优先显示实际账户读数；报告限制输出大小，已过重置时间的计数器标记为“在重置时已过期”，不会因报告内容过大而失败。
  Quota reports show real account readings first and bound their output size; expired counters are labelled as expired at reset, and report size does not cause failure.
- 安装并信任 Codex hooks 后，`SessionStart` 和 `UserPromptSubmit` hooks 会向 Codex 会话提供全局规则更新。
  After the hooks are installed and trusted, the `SessionStart` and `UserPromptSubmit` hooks deliver global rule changes to Codex sessions.
- 评审确认没有文件变化时跳过完整测试套件；未变化的失败作业不重复验证，同一提交已有通过结果时复用验证。长期运行进程限制内存占用，任务和作业列表分块读取；每个 MCP 会话使用一个进程，代码检索由短生命周期子进程完成。
  Reviews skip the full suite when no files changed; unchanged failed jobs are not re-verified, and passing verification at the same commit is reused. Long-lived processes bound memory, task and job lists are read in chunks, each MCP session uses one process, and code lookup runs in a short-lived child process.
- 交互式所有者面板可显示停滞任务和额度来源，并允许所有者直接回答问题。外部回答在配置投递目标且 relay 正在运行时可投递至会话；回复可隐藏看板链接。提及图片的问题会打开面板并要求附图；文字客户端可查看文字版，图片也可发送到 Telegram。
  The interactive owner panel shows stuck tasks and quota sources and lets owners answer questions. External answers can be delivered to a session when a target is configured and the relay is running; replies can omit the board link. Questions that name pictures open the panel and require them; text-only clients get a text view, and pictures can be sent through Telegram.
- 日志截断保留最新输出，并正确区分 HTTP 524 网关错误与 401/403 认证失败。
  Capped logs retain the newest output and classify HTTP 524 separately from 401/403 authentication failures.
- 主控会话中记录所有者给出的回答，避免回答只保留在对话里。
  Answers owners give in controller sessions are recorded instead of being left only in chat.

## 0.1.0-alpha.54

- 看板网址现在直接打开新的网页控制台。旧看板移到 `/board/`；以前发出的项目、卡片和作业链接仍然有效。
- 修复 `continuity web pair` 在普通终端里总是报“controller lease is not held by this owner”：在 Continuity 主机的终端里运行时，不再需要控制者令牌。代理和脚本仍需令牌。
- 控制台首次打开时进入正在干活的项目，而不是列表里的第一个。
- 卡片详情的作业记录可以打开作业时间线。

## 0.1.0-alpha.53

- 新增网页控制台（`/console/`，随安装包提供）：项目切换、概览、看板、关系图与卡片详情，中英文、深浅色，支持手机宽度。
- 新增 `continuity web pair`：配对浏览器后，可在控制台补充要求、追问、增改待办、回答或跳过问题；每次写入先预览再确认，并记录审计。
- `continuity_ask_owner` 与 `notify ask` 新增可选的推荐选项。
- 执行器可通过 `worker configure --execution-host-json` 在另一台 SSH 主机上运行 provider CLI。
- 看板在作业很多的项目上更快：作业列表先返回上一次结果并在后台刷新，项目列表只重算有变化的项目，较大的响应使用 gzip 压缩。
- 旧看板适配手机宽度，脚本出错时显示原因而不是白屏；`CONTINUITY_WEB_ACCESS_LOG=1` 可开启访问日志。

## 0.1.0-alpha.52

- 新增 `writing` 规则包与 `copy` 领域三版文案任务标记。
- 新增最终报告写作质量非阻断检查与 `continuity report lint --file`，并在卡片、报告、CLI、MCP 和看板展示警告。
- 新增并行测试的全机进程上限，多个测试套件共享 `--host-slots` 或 `CONTINUITY_TEST_SLOTS`。
- 新增 `tools/run_tests_remote.py`，可在远程主机选择低负载节点运行工作树测试并在断线时切换节点。
- 新增账号池账本，按账号归类订阅额度、限流和容量状态，并在派发与看板中提供可解释信息。
- 新增唤醒投递判定与真实链路测试，记录投递、失败和重试结果并改善主控接续。
- 新增状态面板 MCP App，提供实时项目、任务、作业步骤和用量视图。
- 新增派发前置摩擦诊断，改善规则投递、项目注册和 worker 派发失败的可操作错误。
- 新增主控接管与租约安全处理，支持会话接管、秘密脱敏和并发控制。

## 0.1.0-alpha.51

- 修复：主控改变状态后的 MCP 精简文本返回末尾带上看板链接（此前链接只在结构化数据里，模型看不到）。

## 0.1.0-alpha.50

- 修复：提交身份不再改动协作者的提交或作者署名。只处理作业在卡片分支上新建、且提交者为外来身份的提交；其他分支、远端分支或标签已有的提交保持不变。`identity audit` 标明每个提交是否已推送到远端。

## 0.1.0-alpha.49

- 新增 `continuity web` 实时只读网页看板（含常驻服务、深链接、网段放行）；主控改变状态后的 MCP 返回附 `board_link`。
- 网页看板新增作业步骤时间线与用量显示（`/api/projects/<id>/jobs/<job>/timeline`）。
- 新增停滞巡检（owner channel 每分钟，或 `worker sweep`）：进程丢失、长时间无输出、等待续跑过久、反复重连容量；被停作业的额度信号保留在 `quota report`。
- 新增提交身份：`identity show/set/alias/audit`，worker 环境注入，作业结束时重建身份不对的提交。
- 新增作业用量与行为提醒（`worker usage`）、规则与文档使用统计（`rules usage`）。
- 新增同批共享看板（`--batch`、`board post/read`）、模型系列约束与 `ui` 领域偏好、任务包风格参照、`humanize-code` 规则包、`lint-diff`。
- 修复：Codex worker 的 MCP 服务继承作业变量，追加需求与看板消息恢复送达；已结束作业的派发占位自动释放。

## 0.1.0-alpha.48

- 一步派发：`worker dispatch --title/--body`（MCP 同参数）先建卡再派发；新卡默认排队。
- 派发时自动建 worktree，并按集成分支上的 `continuity-worktree.toml` 复制或链接依赖、执行准备命令；新增 `worktree create/recipe`。
- 新增 `worker amend`：给运行中的 worker 追加需求，随下一次工具回复送达。
- 失败结果带线路报错原文；新增 `provider-config` 分类。
- 限流、容量不足与 6 小时内恢复的额度用完自动在原会话续跑；后台工作未结束时等待后续跑（`worker background-policy`）。
- 任务包写明唯一执行者；项目可从子目录、worktree 与 MCP roots 识别。
- 作业记录模型进程号；`worker jobs` 显示进程是否存活与距最后输出的时间。
- Claude 原生子代理自动成卡；起始包提示交接过期与未配置唤醒目标；`quota report` 列出每个模型最近的错误；`rules lint` 默认编译器格式。
- 派发性能：代码索引每次只加载一次，账本与事件日志不再重复读取（预览 CPU 3.9 秒 → 0.9 秒）。
- 修复：经包装脚本启动的 worker，报告与提交回收读取卡片工作区。
## 0.1.0-alpha.47

- 新增 `continuity check` 与 `check stats`：在 `continuity-checks.toml` 用 `[[check]]` 登记检查（diagnostics / regex / exit-code），统一输出 `路径:行号: error [id] 说明; fix; why`。
- 交付待审（命令行与 `continuity_report_final`）前运行相关检查：observe 写入报告，enforce 遇错拒绝（`failed_gate=diagnostics`）；派发方任务结束后复跑。
- 规则元数据（class、domain、kind、enforced_by、source、evidence_at）；enforced 规则须指向真实检查，之后不再注入文字。
- `rules context --role --task` 作为唯一投递来源；主控起始包只带指针；超预算的规则照常投递并标记 `over_budget`。
- 新增 `rules lint`；`doctor` 显示规则问题数量。
- 修复：退出码非零但输出未匹配的检查记为失败。

## 0.1.0-alpha.46

- 唤醒中继每个项目一个服务（`continuity-controller-wake-relay-<项目>`），安装后重启并报告 `replaced`；旧的同项目服务迁移，其他项目的保持原样。
- 中继锁与日志按项目区分；状态主机的认领与回写短暂互等。
- `wake-relay setup` 的测试经由运行中的服务投递（新增 `controller wake-relay test`），未投递时报 `attention`。

## 0.1.0-alpha.45

- `notify configure --project all` 跟随所有已登记项目，新项目在话题模式下自动获得话题。
- 唤醒中继从设置目标时的事件位置开始，不再补发历史任务结束。
- 卡片与目标命令对当前主机未登记的项目报 `project_not_registered`；归档已归档的卡说明归档时间。
- agy 插件的检索服务改名为 `search`，适配 agy 1.5.25 的工具名长度限制。

## 0.1.0-alpha.44

- 新增 `continuity board`（可选 `tui` 依赖，Textual）：按项目查看目标、里程碑进度与卡片，以 owner 身份验收、关闭、重开、改优先级、挂里程碑、归档与批量关闭。
- 新增 `task close/reopen/archive/bulk-close` 与 `task list --archived`；归档写入按月 JSONL 并保留索引，归档的依赖视为就绪；新增 MCP `continuity_task_close`。
- 新增结构化项目目标与里程碑（`continuity goal …`、`--milestone`、`goal import-master`），主控起始包与 worker 提示带一行目标。
- MCP 服务在安装版本变化时原地换新（POSIX），保留连接与会话状态并发出 `notifications/tools/list_changed`。
- 新增 `rules retire`；MCP 说明更短；ruff 启用 `PLW1514`。
- 修复：`worker stop` 等监督进程退出；僵尸进程视为已结束。

## 0.1.0-alpha.43

- 新增验证门禁：`continuity-checks.toml` 只从集成 ref 读取；记录 worker 改动的受保护检查（`task update --accept-check-changes`）；派发方在 worker checkout 运行验证命令并记为 `dispatcher-observed`（`worker dispatch --verify`），三个提交连续失败后再派发需人工决定；审查绑定被审提交并附 diff 触发的清单；门禁 `off`/`observe`（默认）/`enforce`（`context-set --verification-gate`，`task update --unverified-reason`）。
- 新增 `worker stop`：SIGTERM 后 10 秒 SIGKILL，job 以 `stopped` 结束，不重试、不计空转轮次。
- 修复：经包装脚本启动的执行器的 checkout 观测（提交取回此前静默失败），只回退到卡片 worktree；后台监督进程以 `-P` 启动、不受调用者目录影响，启动即退出时派发失败（`runner_start`）。
- owner 频道发送 `.gif`/`.mp4`，并逐个说明未发送的附件和原因。
- 基准延迟门禁改为相对同次运行的基线；wheel 安装测试离线运行。

## 0.1.0-alpha.42

- 新增 `controller wake-relay setup`：在主控 T3 会话里一条命令接上唤醒——读取 `T3CODE_THREAD_ID`、确认线程、在状态主机登记目标、以 `t3` 绝对路径安装 relay 服务并发一条测试消息。completion-hook 的说明指向它。
- `worker events --since head` 直接从当前开始；大于最新事件的显式游标被拒绝（`cursor_ahead`，给出当前头）；消费者游标超出被替换的变更记录时从当前头继续并报告 `cursor_reset`；MCP `continuity_events_wait` 一致。

## 0.1.0-alpha.41

- **行为变化**：派发默认要求卡片有独立的 Git linked worktree；没写、写的是项目主检出或不是 linked worktree 时拒绝并给出 `git worktree add` 命令。`collaboration context-set --worker-checkout-policy any-checkout` 退出。
- 新增 `controller wake-target`／`wake-relay`：任务结束只写 `controller.wake-requested`，relay 经持久游标投递到登记的 T3 线程或命令，记 delivered／failed 并退避重试；`--remote` 在主控机器运行，`service install` 常驻；relay 只执行本机 `--t3-executable`，命令型目标需 `--allow-command-targets`。
- `worker events` 增加 `--consumer`、`--since`、`--wait`：持久游标、只返回状态变化、重启不漏；新消费者从当前开始，超出输出上限时分段返回。MCP `continuity_events_wait` 同步支持。
- 并发按渠道和模型管理：`worker configure --channel`，`controller host-capacity`／租约支持 `channel:NAME=N`、`model:NAME=N`，按主机跨项目计数；额度按账号暂停：`worker configure --account`，同账号一起暂停，到重置时刻自动恢复并记原因。
- 空转拦截：连续两轮无新提交、无新验证记录、汇报无新证据时拒绝续跑，`--force --force-reason` 越过；被额度、限流、网关中断的尝试不算一轮。
- 运行环境记录：任务记录调度类、nice、ionice、cgroup、CAP_NET_ADMIN、netns 能力；卡片 `--requires` 声明需求，派发时警告或拒绝，启动后降级也记录。
- worker 提交自动取回到项目仓库的 `refs/continuity/<task>/<job>` 并校验，能快进时更新卡片分支；只 fetch。
- 回复带截图的 owner 卡时带卡片 ID、消息 ID、标题和截图说明，并送到原卡发送方；GLM 指当前一代，GLM Flash 单独成族。

## 0.1.0-alpha.40

- 新增原生执行器 Antigravity CLI（`agy`），与 Codex、Claude 并列：`worker configure --provider antigravity` 注册时核对模型并记下它支持的 effort，派发时超出范围的 effort 降到最高一档；worker 在卡片工作树里运行，续跑沿用同一个 agy 会话；`continuity agy inspect` 读取版本、模型、设置、hooks、skills 和额度。
- agy 额度按用量自动判断：读取 `/usage`，按模型所在组取最紧的窗口并连读三次；自动选模型时缺失或过期的记录当场刷新，每次 agy 任务结束后也刷新；同一轮的多个执行器共用一次读取；`quota tick` 按执行器自己的客户端刷新。
- 新增 agy 插件 `continuity-plane`（协作 skill、两个 MCP 服务、生命周期 hooks）和 `continuity agy install`／`status`：默认装到工作区，可选全局或 SSH 桥接。agy 没有压缩、子代理和会话结束 hook：每轮结束保存交接，会话开始或续接后的第一次调用时恢复；工具调用后的提醒在下一次模型调用前注入。
- 通知通道：命令行发出的 `notify send`／`stage`／`action` 进入项目话题；Telegram 拒绝请求时日志写明接口和原因。

## 0.1.0-alpha.39

- 所有者通知通道改用 Telegram Bot API 9.4–10.4 的新显示：按钮按用途着色，处理过的按钮变灰并保留选择，时间按所有者手机的时区显示，长内容折叠；阶段报告、完成汇总、进度报告和故障提醒改为富文本消息（标题、表格、可展开段落），不支持时退回原格式，webhook 仍为纯文本。
- 新增 `/panel` 小组件面板（置顶，按项目切换，点任务打开卡片，点刷新取最新数据）和可置顶、每 5 分钟原地刷新的 `/status`。
- 中风险审批的二次确认改为只有所有者可见的临时消息，消失或取消不改变决定；回复转发后用 👀／👌 表示已转达和已读，不再另发确认消息。
- 机器人开启话题模式后，每个项目一个话题，卡片和报告按项目分开，在话题里发消息直接转给该项目。
- 新增 `continuity storage register/report/gc`：按卡片登记工作目录、临时目录和派发任务目录；报告显示各存储层用量和剩余空间，列出未登记目录并建议归属；`gc` 默认只预览，`--apply` 只清理已结束卡片的干净临时目录（Git 工作树用 `git worktree remove`，保留分支），并截短已结束任务的输出日志。本版只管理本机。

## 0.1.0-alpha.38

- 新增可选的所有者通知通道 `continuity notify`：Telegram 上的状态、列表与待处理视图，按钮，待办卡，带实测数据和截图的阶段总结，定时报告，对任意消息的追问，Agent 自定义按钮，可部分批准的审批，以及失败、中断、限额提醒和每小时完成汇总。默认关闭。
- 新增 `continuity_ask_owner`（默认工具列表之外，可按名称调用）与 `notify ask/questions/answer`：问题持久保存，第一个回答生效，到期通知提问方；标记回答后继续的问题会叫醒会话。
- 新增 `notify bind`（一次性链接绑定，终端确认）、`notify unbind`、`notify service install/uninstall/status`（systemd 用户服务、launchd、Windows 当前用户登录启动项）；`serve` 同一主机只运行一个，后台日志写入 `owner-channel/serve.log`。
- 新增 webhook 通知：可选依赖 `continuity-plane[webhooks]` 通过 Apprise 发送到飞书、钉钉、企业微信、Lark、Slack、Discord、Teams、ntfy、Bark、邮件和通用 JSON；地址只保存在私有文件中；可以不配置 Telegram。
- hooks 记录 `StopFailure` 和额度等待通知（`session.stop-failed`、`session.quota-wait`），通知通道据此提醒。
- 修复原生 Windows 自 Alpha22 起无法导入 CLI（`No module named 'fcntl'`）以及读取变更时 SQLite 整数溢出的问题；公开 CI 新增 Windows 任务。

## 0.1.0-alpha.37

- 自动回退与手动交接共用同一份上下文（工作目录、分支、HEAD、最新 next_action、未提交改动、上一份报告）；卡片已有提交、会话或报告时，dispatch 拒绝从头开始，除非传 `--fresh`。
- 卡片更新失败后，dispatch 拒绝启动，除非传 `--ignore-failed-update`；每次派发结果显示实际使用的 next_action 及其时长。
- MCP 派发预览不再改动卡片，并返回 `preview=true`。内容策略拒绝时显示供应商原始信息；评审卡可选择自动换到其他模型家族。
- MCP 启动 worker 可从服务端令牌文件读取主控令牌（`CONTINUITY_CONTROLLER_TOKEN_FILE`）。
- 修复 `worker queue run` 自引入以来无法启动任何 worker 的问题（每个请求都以 `TypeError` 失败）；同一模型的排队重试继续原会话。
- 错误信息写明字段、实际大小与上限；`next_action` 上限提高到 4096 字节；`task update` 新增 `--dry-run`，缺少 `--actor` 时返回结构化错误。
- MCP `continuity_task_add` 接受字符串或列表形式的 `exit_criterion`，并支持 `body_file`。Gitea 不可用时，评审请求的错误写明后端和替代办法；队列命令会说明有没有 runner 在消费。
- 新增更新检测（每 24 小时最多一次，后台进行，`CONTINUITY_UPDATE_CHECK=0` 关闭）和显式的 `continuity self-update`；`doctor` 显示 CLI、MCP 与插件的版本差异。
- MCP 服务器发现升级后回复一次并退出，宿主自动重连到新版本。
- 修复 `collaboration reconcile` 未传 `--root` 时崩溃的问题。
- `continuity_events_wait` 每个 job 结果只返回一次；bridge 配置支持按项目设置 `watch_projects`。

- hooks 的结束提醒不再按共用的主控名字匹配：其他项目的事件只有通过 `CONTINUITY_WATCH_PROJECTS` 或本会话的 `session bind --role controller` 才会送达（移除按 controller lease 匹配的规则）。
- 每个 job 结果只提醒一次：`attempt.finished` 与 `job.*`、重复行、`job.lost` 之后的 `job.completed` 合并为最终结果，跨 hook 调用也一样。
- `continuity_report_final` 和 supervisor 附加的报告会从 worktree 写出分支、HEAD 与同集成 ref 的 merge-base，缺失的分支／提交由它补全，并标出 worker 所报内容（`branch`、`commit`、新增的 `base`，或正文中的“base …”）与 worktree 不符之处。

## 0.1.0-alpha.36

- MCP 新增 14 个一等工具：`continuity_start`、`continuity_task_add/update/show/list`、`continuity_handoff_write/show`、`continuity_worker_dispatch/jobs/report`、`continuity_events_wait`、`continuity_progress`、`continuity_report_final`、`continuity_review_request`。参数由 CLI 定义生成，与 CLI 共用执行路径和身份守卫；`continuity_plan` 保留全部操作。
- 两个 MCP 服务器的 `initialize` 返回使用说明（instructions）；工具描述改为“什么时候用”。
- 省略 `root`／`project_id` 时依次取 `CONTINUITY_PROJECT_ID`、当前目录所在项目、唯一已登记项目；仍有歧义时错误信息列出可选项目。
- `continuity_task_add` 要求非空正文；`continuity_worker_dispatch` 默认只预览，`launch=true` 才后台启动。
- `continuity_events_wait` 跨项目等待执行者事件，按成员在服务端保存读取位置，首次从当前末尾开始，不回放历史。
- hooks 的结束通知逐条写出下一步 MCP 调用，并覆盖 `CONTINUITY_WATCH_PROJECTS` 和当前主控持有租约的其他项目。
- PostToolUse 发现 shell 里的 `continuity` 命令已有 MCP 等价工具时提醒一次（每会话最多 3 次，`CONTINUITY_MCP_NUDGE=0` 关闭）。
- 执行者提示词、会话开始提示和 skills 改为先写 MCP 工具名，CLI 作为后备；提示词里写明 project_id、task_id 和 assignee。
- 新增 `continuity observe adoption`：按会话统计 MCP 与 CLI 的使用次数，列出仍走 shell 的操作；hooks、MCP 服务器和 CLI 入口只记录次数和操作名，`CONTINUITY_ADOPTION_TELEMETRY=0` 关闭。
- 新增 `tools/run_agent_adoption_eval.py`：用真实 Claude Code／Codex 会话在隔离数据目录中比较不同版本的采用情况。
- `continuity worker wait` 在执行者结束时退出，可作为宿主后台任务运行；`worker report` 默认只返回前 2 KB、标题和总长度。
- 压缩后恢复改为一段简短文本；每个会话的 hook 注入有总预算（`CONTINUITY_HOOK_BUDGET_BYTES`，默认 6 KB）。
- 读取变更改用已有的 changes 索引定位；CLI 按需导入模块、只构建用到的子命令；`release_version` 不再在导入时哈希全部源码。
- 代码检索：定义优先、支持限定名、返回用法；索引 C/C++ `using` 别名与 `typedef`；新增 `benchmarks/code-locate` 标注集与 `tools/run_code_locate_benchmark.py`。
- 本地卡片可修改正文、标题、目标、优先级和验收条件（记录版本号与 sha256）；`task add` 拒绝空正文；创建时可声明未完成的依赖。
- 新增 `worker handoff --to-model`、`--min-tier`／`--deny-model`、`worker configure --tier`；短时 429 先在同一模型重试；新增 `review` 模式，非法取值的错误列出合法值。
- 失败分类只读取终止错误事件；解析 "Your limit will reset at …"；`controller acquire --token` 使用传入的令牌；工作目录不存在时在启动前报错。
- 新增 `attempt.retrying` 与 `job.completed/failed/interrupted/lost` 事件；报告标明 final／interim；进程消失的运行记为 `lost` 并释放容量；新增 `collaboration reconcile`；交接计划上限 4 KB。
- 新增 `continuity-mcp --proxy ssh://HOST`（以及 `continuity-search-mcp`）：缓存工具列表、断线重连、只对只读或带 `operation_id` 的调用重试。
- 执行者提示词先放固定规则与用法，再放任务内容。
- 默认 MCP 工具列表不含高级 State 工具与按操作拆分的 Todo／协作别名（`CONTINUITY_MCP_TOOLSET=full` 显示全部）；`continuity_plan` 的 action 改为字符串。
- 新增 `tools/measure_session_cache.py`：按会话统计提示缓存命中率与重建。
- README 改为产品首页；完整命令、MCP 工具与 hooks 参考移到 `docs/commands.md`。

## 0.1.0-alpha.35

- 新增 cursor-based `worker events --follow`、`inbox wait` 与 unread count；完成、失败、限流和阻塞不再依赖监控时间窗。
- `job.json`、worker index 与 result 同步 running／终态、exit_code、完成时间和实际 cwd／HEAD；心跳记录 idle 时长及 build-lock 诊断。
- supervisor 无运行 binding 时不再重放历史；有 binding 时从启动 cursor 增量核对。task show 默认预算提高到 64 KiB，旧正文依赖只给迁移提示。
- 增加可选 host 级声明容量、cooldown 自动 expired、项目 fallback policy、transient retry 后显式改派与非阻塞 completion hook。
- `queued` 保留 assignee，新增显式 `--unassign`；活动 controller lease 可凭理由改派；superseded 作为依赖终态。
- 新增可选 canonical repository PATH Git write guard；明确它是防误操作，不是安全沙箱。默认仍不修改 Git、账号或 provider 配置。
- [发布说明与限制](docs/release-alpha35.md)。

## 0.1.0-alpha.34

- HTTP 401／403、Cloudflare／代理拦截与 gateway 诊断不再因通用 “policy” 字样误判为内容拒绝；明确模型安全标记仍优先。
- 旧误标 job 可从原始证据自动重分类；必要时主控可用精确 job、理由和 actor 执行 `worker clear-policy-review`，记录幂等更正并允许原线程续跑。
- [发布说明](docs/release-alpha34.md)。

## 0.1.0-alpha.33

- dispatch／resume 使用增量安全索引，不再在每次派发时反复分页重放完整 change log；首次顺序回填，之后只读新增尾部。
- 空 task body 在策略历史与 worker 目录处理前失败；`batch-list` 超大预算自动封顶并提供快照 cursor。
- controller lease 明确区分过期、owner、缺 token 与 project-scoped token 不匹配。
- [发布说明与实测](docs/release-alpha33.md)。

## 0.1.0-alpha.32

- reservation 绑定 host/boot 指纹，新增 stale 库存与显式 host reconcile；重启遗留不再先占容量，clear 结果明确。
- 本地卡片支持依赖与 dependencies-ready 过滤；本地和 Gitea task list 统一返回有界 paged envelope。
- 非代码 decision 可省略 commit；dispatch-health 显示暂停原因、task/attempt 和容量作用域。
- 普通 change 追加不再读取完整历史，降低大项目 task add/update 延迟。
- [发布说明与 MCP 重启边界](docs/release-alpha32.md)。

## 0.1.0-alpha.31

- inbox send 的 message_id 可省略并由服务端生成；显式 ID 保持幂等，CLI 与 MCP 使用同一合同。
- MCP 工具输入异常统一返回 structuredContent、failed_gate、error_type 与 isError，不再泄露裸 KeyError。
- inbox 支持单条、--before 或 --all 的受限批量 ack，随后可 archive 已确认消息；handoff 给出批量处理命令。
- handoff root／project 不一致错误同时显示请求值和两边注册身份；schema／argparse 条件字段进入回归合同。
- [发布说明](docs/release-alpha31.md)。

## 0.1.0-alpha.30

- 新增本地持久、单实例的 worker 派发队列：面板开关、容量／quota／cooldown 门、临时失败退避回队和显式状态；不再依赖外部 filler 脚本。
- handoff 低预算优先保留待决事项、阻塞／失败 attempt 与报告对账，并明确 inbox unread／ack；Todo 区分 assigned／running 并显示 blocker。
- usage limit 归为可恢复 quota exhaustion，自动记录已知 reset、暂停 origin/model，并纠正旧版可恢复的 policy-review 误标。
- task update 支持 JSON batch／stdin；reservation 明确 live／stale／unknown；项目 integration_base 自动进入 worker prompt 且不授予合入权限。
- [发布说明与限制](docs/release-alpha30.md)。

## 0.1.0-alpha.29

- 有界 `controller start` 合并计划、下一步、工作 profile、获批记忆与仓库知识；快速 handoff 不再默认同步扫描。
- 分域记忆、原生笔记候选导入、显式采纳／撤销、项目锁定 profile 与共享知识人工导出。
- inbox 归档、观察到的额度暂停、预留冲突诊断和顺序 JSON 批量更新。
- [发布说明与边界](docs/release-alpha29.md)；[使用规范](docs/controller-memory.md)。

## 0.1.0-alpha.28

- 修复 Gitea 本机 tea 登录别名的兼容性：支持空格、冒号、Unicode 和连字符；保持实例匹配与控制字符拒绝，不要求改名或迁移原生凭据。
- [发布说明](docs/release-alpha28.md)；协作权威与存储边界延续 Alpha27。

## 0.1.0-alpha.27

- 原生 Gitea Issue／PR 后端，经成员本机 tea CLI 连接私有仓库；任务 CLI／MCP 共用合同，无额外 Continuity 服务。
- 共享认领、接受后交接、真实 PR 请求评审、合入验证、并发冲突、模糊写入去重与完整分页后 ACK。
- 仓库声明／全局数据根分离，安全默认 `.gitignore`；不读取或迁移原生 Token，不把缓存变成第二套任务权威。
- 主控交接读时对账报告／终态／未确认消息，自动草稿、持久 consumer、task 别名及改派／派发快照保护。
- [发布说明与边界](docs/release-alpha27.md)；[Gitea 模式](docs/gitea-collaboration.md)；[配置规范](docs/collaboration-storage.md)。

## 0.1.0-alpha.26

- worker 提前更新卡片状态后仍自动挂载最终报告；保留新 attempt、重新指派和手工状态保护，失败写入可重放。
- MCP 的稳定 executor_id 与连接/session 分离；卡片投影的 Todo 激活使用明确 assignee，拒绝无身份激活和其他执行者抢占。
- hook 提供已知上下文的完整命令；超长清单提醒去重，已有卡片不再自动建立第二份 Todo。
- reference import-tsv/export-tsv 支持稳定键、扩展列、原子冲突拒绝与候选声明；不自动覆盖仓库索引或声称已经阅读。
- MCP lookup 可通过显式 bridge_config 精确映射 SSH 仓库；不转发本机 cache/data 路径，不读取原生账号数据，不提供任意远端进程管理。

## 0.1.0-alpha.25

- 派发/续跑预算与适配器 effort 透传；Todo 默认开放卡并可筛选；多事件 wait；原子 body-only 更新；批次 metrics。
- 完整文本规则导出及镜像漂移检查、有界哈希代码路标、项目 lesson、会话/批次绑定和非追溯 token 差额。
- 权威集成引用与 checkout HEAD 分离；结构化主控交接在主控压缩前、批次记录后刷新，新会话读取同一份计划。
- 项目显式启用主控 fence、同卡派发预留、原机/profile/client-family 名额和串行 controller run。启用后使用 guarded ledger v4，旧 dispatcher 明确拒绝；不拦截绕过工具的 Git。
- Claude 子代理 hook 记录 origin-scoped 观察事件，不复制原生 transcript，不推断退出码/成功。受控 hook 测试不代表自然发生的原生子代理覆盖或长期节省。
- 首次启用主控 fence 前须升级该项目所有派发 CLI/MCP；安装不自动启用 guarded ledger v4。已有 MCP 会话升级后需重连。
- 批次在主控及账本锁内重新校验租约，幂等重试补写交接；自动接替原子替换派发预留，租约或名额不足时保留原 attempt 结果。迟到结果不覆盖人工确认；共享交接刷新失败时明确告警，本地压缩保存继续。

## 0.1.0-alpha.24

- Worker 启动校验卡片；当前 attempt 结束投影到待评审或阻塞，保留迟到结果保护和离线补写。事件并发游标、分页和安静等待不再跳过未交付结果。
- 提供 dispatch/resume/report、持久报告附件、原线程有界暂时重试、实际运行依据推荐及 cooldown。认证失败、策略拒绝和不完整输出不自动换渠道重试。
- Todo 可投影任务卡；增加 commit 绑定的结构化验证、单次 merged、集成批次、来源明确的决定和 STATUS 投影。协作元数据不授权真实合入、推送或部署。
- 全局/项目规则按受众交付，支持版本、哈希附件、完整导出、启动快照和受影响 worker 查询；提示词从卡片及规则组装。一手资料库保存在外部数据根。
- CLI、MCP、help、Skills 和 hooks 共用计划入口；默认简短检索、严格输出预算、变化时去重通知及压缩后主控现场恢复。
- 支持指定远端端点的 SSH hook/CLI 桥；修复已安装 host-hook 对 --config 的入口路由。真实 Claude 原机手动 /compact 已验证；自动阈值与长期业务会话效果尚未验证。
- 宿主原地采集真实 token/提示词缓存元数据，区分注入成本、字节估算与未知价格。无统一节省率或实际费用承诺。
- 原机/profile 执行隔离和持久工作目录检查；不复制凭据、私有配置或原生会话库。公开导出拒绝覆盖非空路径。
- 按维护者决定撤销 Claude 原生额度自动查询计划，不设额度轮询服务；已有显式记录和受批准交接保留。未接入任何外部账号体系。

## 0.1.0-alpha.23

- CLI 与两个 MCP 共用发行版本；MCP 握手不再错报 alpha20，运行中包被升级后返回明确的进程重载提示，不限制普通项目工作。

- Codex 与 Claude 共享有界 session handoff：压缩前保存，压缩后静默接续，重复恢复事件只注入一次；跨 Session 不复用返回点。
- Claude 插件具有实际 manifest、MCP 和生命周期 hook；新增 `continuity-host-hook`，使用核心包的解释器执行 checkpoint create/verify。
- 净计量计入 hook 注入字节，允许负收益，按 Session/命令汇总；CLI brief/JSON 的实际返回字节统一计量，observe 无需 State profile。
- 任务卡/Todo 下发执行建议；支持日常、复杂且可等待、速度优先和模型不可用时的子任务候选。显式保存到卡片后跨压缩保留。
- 日常适配任务在 Sonnet/Sol/Grok/GLM 四者间按最少计划次数均分，先修复历史偏差；用途决定平局优先级，Astra/Opus 仅在难题/对抗审查池分摊。携带思考档位，保存幂等、并发原子，读取不影响分摊；与宿主及主控模型无关。
- 增加可覆盖的场景预设、拥挤降权及不可用候选排除；推荐同时提示独立拆分、移交与保持整体的条件，不自动派发或限制本地工作。
- 核心、Codex 三个插件与 Claude 插件均为同一版本。本地插件启用与活跃进程重载仍由宿主管理。

## 0.1.0-alpha.22

- 面向 C/C++/Objective-C 的函数、结构体、枚举、typedef、宏和配置键索引；多词查询按 AND 语义匹配。
- 协作卡默认摘要输出，支持筛选和字节预算；增加 dispatched/completed/merged、branch/commit/verification 字段。
- 恢复包检测到旧来源或租约时显式标记 `[STALE RECOVERY]`，首动作改为核对当前状态。
- packet 合并有限的在途卡和 TodoQueue；增加 fail-open 宿主生命周期桥接示例。
- 本地记录检索响应字节、grep 估算字节和缓存状态，并在 observe report 中汇总。
- `continuity status --root ROOT` 可直接渲染；不启用 usage 自动移交，不修改远端项目。

## 0.1.0-alpha.21

- 新增 source-bound `work add`、`decision add`、`constraint add`：默认预览，显式应用通过 State MCP/CAS，更新 checkpoint 和投影；重复添加不重复生成事件。
- 任务 update 可设置 assignee；同执行者按 lane 计数，支持子身份，并修复原子替换期间的并发文件锁。
- 修复中英混排、空格、全角字符和大小写的词汇别名匹配，同时避免 Latin ID 的局部误命中。
- 新增 CLI/MCP 持久收件箱、幂等投递与确认，以及有界 packet/hook 提示。不会强行唤醒或抢占宿主会话。
- CLI 预期错误返回简明结构化诊断；status 可直接运行。补充运行中 MCP 客户端重连与工具可见性验收说明。
- 核心包与三个 Codex 插件使用同一发行版本。HTML 原型不包含在本次发行中；未宣称未经测量的 token 节省。

## 0.1.0-alpha.20

- 默认关闭长命令后的进度提示，避免每分钟生成阶段性汇报；只在显式开启时注入。
- 增加简明技术中文/STE100 风格输出规则，作为报告渲染层，不作为常驻 skill 或执行门。

## 0.1.0-alpha.19

- MASTER 计划路由成为 TodoQueue 的绑定来源；旧 Work 不再自动覆盖当前 MASTER 顺序。
- 计划 hash 发生变化时，队列转为需对齐状态，保留已完成 evidence 和真实 blocker。
- 新增 `continuity plan inspect`，只读返回当前 MASTER 路径、hash 和有界章节摘要。

## 0.1.0-alpha.18

- MCP 暴露 `continuity_todo_compile/list/complete/block`，TodoQueue 不再只是 CLI，Agent 可直接按序推进。
- TodoQueue 工具只写项目侧车，不写 State/SQLite，不授予外部效果权限。

## 0.1.0-alpha.17

- 新增 intent TodoQueue：多事项用户请求自动拆分、持久化、按序推进和完成切换。
- TodoQueue 使用项目侧车，不写 SQLite，不授予 claim、完成或外部效果权限；只读 State 也不阻断普通代码/测试推进。
- UserPromptSubmit 注入当前 todo 与精确完成命令，Stop hook 在队列未完成时自动续接。

## 0.1.0-alpha.16

- 新增受控 Stop hook：明确执行意图、State 新鲜可写、active Work 和可继续 next_action 同时满足时，自动创建一轮 continuation。
- 旧 State、只读/过期来源、项目根错绑、开放 blocker 或 Stop 重入时自动放行，避免无限循环和错误仓库续跑。
- 增加 Stop hook 生命周期测试，验证自动续跑、重入保护和 stale/read-only 静默退出。

## 0.1.0-alpha.15

- 修复 continuity_work_activate 参数错误只返回笼统信息的问题，现在报告缺失字段、未知字段、
  standard/delivery 冲突和 expected_head 格式错误。
- queued task packet 明确标记不得覆盖 authoritative Work；旧 Session 即使看不到新 MCP 也会
  收到一次兼容任务提示。

## 0.1.0-alpha.14

- 新增 provider-neutral 协作账本：项目注册、任务卡、临时 assignee、ready-for-review 和只读
  effect request 队列。协作元数据不授予完成、push、merge 或部署权限，损坏时普通本地工作继续。
- 新增 global/project 词汇记忆与有界 collaboration packet。项目别名覆盖全局别名，明文
  secret 被拒绝，Codex UserPromptSubmit 只对命中的任务或词汇做一次小量注入。
- 新增 skills-audit 与 worktree-inventory report-only CLI，识别描述预算、重复/坏 metadata、
  dirty worktree 与可清理候选，不会自动修改宿主配置或删除 Git 对象。
- doctor 增加 collaboration ledger 健康状态；State、packet、协作元数据分别报告，协作降级
  不会把项目置为只读。
- MCP 增加只读 continuity_collaboration_packet，供 Codex 及其他客户端读取统一的
  任务和词汇提示卡。

## 0.1.0-alpha.13

- 开发安装器仅修改 Continuity 集成字段，使用只读指纹校验保护 provider 凭据、认证文件、
  模型、路由与独立 profile；拒绝在公共片段中夹带认证信息，不在竞态后整份回滚配置。
  安装器不成为业务命令门。原生探针改为验证真实插件信任，并等待压缩轮次结束后再续跑。
- 新增独立 advisory 前后工具 hook，普通成功操作默认按 `1/16` 采样，失败、识别到的副作用和
  Continuity MCP 调用保留观测。它不访问 State、不运行 Git、不改写工具输入；残留 `strict`
  环境变量也不能让这个入口拒绝命令。记录不包含命令、源码或响应正文。
- 压缩后恢复入口漏送时，下次工具调用只补一次不超过 `1 KiB` 的检索提示；若先到达用户消息，
  则仅尝试一次当前 resume。标记按 Session/项目隔离、10 分钟过期、原子消费；正常恢复送达后
  清除。失败继续普通工作，不重装插件、不修改 Codex 配置、不复活未经验证的旧 Work。
- doctor 按目标项目匹配观测，并区分恢复成功与仅发出降级提示；不把安装完成等同于实际采用。
- advisory 脚本兼容已发布的 alpha12 launcher，不要求旧 CLI 识别新参数；按显式工作目录归属
  观测，限制自由文本标签大小，拒绝将未验证 checkpoint 或过期租约的 Work 注入上下文。
- 增加原生宿主探针：先检查 hook 装载，再调用真实 compact 接口。未受信任或未装载的 hook
  不构成采用证据；宿主实际窗口与配置值分别记录，不用缓存命中代替 token 收益。
- hook launcher 在已删除的插件缓存路径失效时，会回退到当前 `PLUGIN_ROOT`；没有可用脚本时
  静默退出，避免旧缓存把普通操作变成工具错误，也不会擅自加载另一版本的 hook。
- 安装器检测到 cc-switch 接管 Codex 配置时改为 `deferred` 并在写入前退出；不与 provider
  投影竞写，也不把 marketplace/hook/MCP 的瞬时写入误报为持续生效。
- cc-switch 完全卸载成为受支持的机器状态；部分残留仍拒绝安装。当前 opencodex 管理的
  Codex config/catalog 与 systemd/basic-auth 稳定配置纳入进程内 HMAC 指纹，任何并发漂移
  都会中止 Continuity 安装。
- 明确检索降级指引：工具不可用时可使用 CLI，成功但零命中后直接窄检索。空结果在 MCP
  元数据中标记，保留原回执哈希和字节合同；未宣称修复宿主工具可见性或完成真实任务验收。
- 修复长测试/构建句柄被阶段性汇报遗忘的采用缺口：advisory `PostToolUse` 发现仍运行的
  shell `session_id` 时，只注入一次 `write_stdin` 轮询提示；不调用 State、不获取 claim、
  不阻断命令，已完成命令不会产生提示。
- doctor 会解析 marketplace 实际指向的插件，校验 6 条 hook 命令、脚本入口、no-op stub、
  包版本、active claim 80% 租约预警和 resume packet 体积；陈旧 cache 不再被误报为 ready。
  Interaction Cursor 将明确“继续/执行/完成”的用户输入保持为 continuation，信息型问题才
  进入 answer-only；PostCompact 只做 canary，恢复上下文仍由 compact SessionStart 注入一次。
- 迁移提示：旧版本写入的 `remain-read-only` 状态需要一次受控 reclaim 事件才会恢复；新版本
  不再产生该默认停等状态。没有旧 State 的项目不需要额外迁移命令。

### 安装


~~~bash
python -m pip install --upgrade continuity-plane==0.1.0a13
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.13
codex plugin add continuity-plane@continuity-plane
codex plugin add continuity-plane-search@continuity-plane
codex plugin add continuity-plane-state@continuity-plane
~~~

安装插件后新建 Session，使新的 manifest、MCP 工具表和 hook hash 被加载。

## 0.1.0-alpha.12

### 相比 0.1.0-alpha.11

- 合入 idle source rebind、checkpoint 前后 source/evidence 校验和压缩恢复修复。来源变化
  时恢复会明确报告门条件，不再把旧 Work 静默注入当前 Session。
- 新增 `continuity-codex-hook` 包入口，hook 复用已安装的 Python 运行时，不再依赖失效的
  旧缓存路径或平台特定的 `python3`/`py -3` 别名。
- 同一 canonical 内容重新规划时生成新的 attach evidence；完全绑定的 delivery Work 可以
  在 source、workspace、predecessor、expected ref 和 effect 均通过校验后受控 rebind。
- 大型仓库启动检测按块读取 Git 文件列表，降低 hook 的峰值内存和上下文输入；压缩后的
  `SessionStart(source=compact)` 继续使用有界 packet，不重复注入完整历史。
- 保持 alpha.11 的零阻断 core、可选 search/State MCP、增量索引、非阻断 checkpoint 和
  原子 Work transition。普通编辑、构建、测试和读取不因 State 暂不可写而停下。

### 验证与边界

- 受影响恢复、activation、MCP binding、插件和公开构建聚焦测试 `91/91`；公开镜像构建
  `148` 文件，公开测试 `52/52`，隐私/依赖/仓库校验通过。
- alpha12 已发布到 PyPI 和 GitHub Releases。当前 matched A/B 没有达到统一的 `30%` 输入
  token 门，不宣称普遍 token 节省。

### 安装

```bash
python -m pip install --upgrade continuity-plane==0.1.0a12
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.12
codex plugin add continuity-plane@continuity-plane
codex plugin add continuity-plane-search@continuity-plane
codex plugin add continuity-plane-state@continuity-plane
```

安装插件后新建 Session，确保新的 manifest、MCP 工具表和 hook hash 被加载。

## 0.1.0-alpha.11

### 相比 0.1.0-alpha.10

- Continuity State 暂时不可写时，普通代码编辑、构建、测试和读取继续执行。MCP 通过
  `read_only_scope=continuity-state`、`ordinary_project_work_allowed=true` 和
  `project_next_action=continue-ordinary-project-work` 明确限制范围，生成的 STATUS 也不再把
  Session 表述为全局只读。
- lifecycle 遇到过期 claim、陈旧来源或落后投影时不再注入旧 Work。启动、压缩和 adapter
  故障均保持非阻断；core 仍只注册 `SessionStart`、`PreCompact` 和 `PostCompact`，不注册
  命令拦截 hook。
- `continuity init` 现在一次性建立 proposal、genesis Event 和 verified checkpoint；checkpoint
  发布失败会清理本次初始化并允许安全重试。旧 revision 0 项目仍可继续 attach。
- 新增按仓库隔离的增量代码索引。它只读取 Git tracked 文件，复用未变化文件，只返回
  path、line、symbol 和 file hash。可选 search plugin 通过单工具
  `continuity_context_lookup` MCP 暴露检索，不加载 Skill，也不建立 State binding。
- State plugin 改为 MCP-only；普通问答不再因插件安装而自动加载 State Skill 或调用 inspect。
  `continuity doctor` 会分别验证 State MCP 与 Search MCP 是否真正启用并自动批准。
- 修复公开 wheel 缺少 `continuity-search-mcp` 入口的问题。PyPI 安装后的 search plugin 与
  本地开发版现在使用同一命令合同。

### 验证与边界

- 全量测试 `2037/2037` 通过，`31` 项按环境跳过；受影响面 `134/134`、公开构建 `142` 个文件、
  repository verifier、隐私扫描、真实 init/inspect 和 stale-State MCP smoke 均通过。
- 现有 matched A/B 的输入 token 降幅仍未达到 `30%` 目标。alpha.11 不宣称所有项目都能获得
  统一 token 节省，也不把缓存命中率等同于上下文成本下降。
- Codex 按官方插件加载规则在安装后的新 Session 中提供新工具。已经运行的 Session 需要进入
  新 Session 才能可靠获得 alpha.11 的插件 manifest 和 MCP 工具表。

### 安装

```bash
python -m pip install --upgrade continuity-plane==0.1.0a11
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.11
codex plugin add continuity-plane@continuity-plane
```

大型仓库再安装 `continuity-plane-search`；需要显式 State 操作时再安装
`continuity-plane-state`。安装或升级后新建 Session。

## 0.1.0-alpha.10

### 相比 0.1.0-alpha.9

- 将 Codex 集成拆分为轻量 core、可选有界检索和可选 State MCP 三个 profile。core 只注册
  `SessionStart`、`PreCompact` 和 `PostCompact` 生命周期，不注册 `PreToolUse`、
  `PostToolUse` 或命令副作用门。
- core 的默认策略改为非阻断 `auto`：压缩前创建 checkpoint，压缩后验证 canary；恢复失败、
  陈旧来源或不可用 State adapter 只记录并继续普通开发，不把业务 Session 置为只读。
- 压缩恢复改为使用 Codex 原生 continuation，不在自动压缩后重复注入完整 Execution Packet，
  降低恢复阶段的模型可见输入和重复回答风险。
- 新增 `continuity context search` 有界 current-worktree 检索和完整 JSON receipt，绑定 Git
  revision、文件 hash、行 hash 与输出预算；自动 Skill 装载仍需按项目和任务类型通过实测门。
- 增加 provider JSONL 的流式脱敏观测与 matched A/B 对比工具，统计 input/output token、工具
  输出、Skill/治理文档读取、压缩链和重复回答，原始 transcript 不写入 Git。

### 验证与边界

- core profile、State MCP、生命周期和公开构建聚焦测试通过；三仓无副作用 shell 探针 `6/6`
  到达执行层，命令门禁为 `0`。
- 两组真实 matched A/B 各 `3+3`：输入 token 中位分别下降 `12.14%` 和 `2.36%`；输出
  token 中位下降 `28.84%` 和 `13.70%`；工具输出一组下降 `41.46%`，另一组增加 `2.62%`。
  两组一致性 veto 均为 `0`，但输入 token `>=30%` 门未通过，因此 alpha.10 不宣称通用
  token 节省率。
- alpha.10 仍为预发行版。自然 `1M/900K` 长 Session 的压缩间隔、恢复读取和 accepted Work
  收益仍待长期实测；Docmost connector、Obsidian Canvas/Bases 与 shared-strong 部署仍为
  planned capability。

### 安装

核心包：

```bash
python -m pip install continuity-plane==0.1.0a10
```

Codex plugin：

```bash
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.10
codex plugin add continuity-plane@continuity-plane
```

大型仓库可另外安装 `continuity-plane-search`；需要显式 State MCP 工具时再安装
`continuity-plane-state`。安装或升级 plugin 后请新建 Session。

## 0.1.0-alpha.9

### 相比 0.1.0-alpha.8

- 一个 Codex Session 可以显式绑定多个独立项目根。MCP 启动不再从 `cwd` 预绑定；每次
  成功的 `continuity_resume(root=...)` 加入项目集合并切换 active root。不同项目的
  claim、checkpoint、revision 和副作用权限保持隔离。
- 已建立 Session binding 后，未绑定 root、缺少 profile、profile digest 失配或损坏
  binding 会在 CLI/State 写入前 fail-closed，终端 `cwd` 不能覆盖显式项目身份。
- 治理根与外部 delivery workspace 可以在同一 Session 中交替使用；外部仓库仍由
  workspace registry、repository digest、expected HEAD/ref 和 `repo://` scope 约束。
- 修复 packaged MCP 与 Codex plugin 的多根路由合同，并将 server handshake 版本同步
  到 alpha.8 协议线；补充 legacy 单根 binding 迁移和多根 profile 完整性校验。

### 验证与边界

- MCP binding、plugin lifecycle、跨根切换、未绑定写拒绝和严格 schema 聚焦测试
  `46/46` 通过；ruff 检查通过。
- 两个独立治理根的显式双项目 resume 在无关 workspace cwd 下通过；项目身份按请求
  root 返回，未修改业务仓库或直接写入 SQLite。
- alpha.9 仍为预发行版；跨项目自动合并 Work、跨设备唯一 claim 和跨项目 token A/B
  仍按各项目 runtime profile 与后续验收门执行。

### 安装

核心包：

```bash
python -m pip install continuity-plane==0.1.0a9
```

Codex plugin：

```bash
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.9
codex plugin add continuity-plane@continuity-plane
```

安装或升级 plugin 后请新建 Session。跨项目 Session 在每个项目首次工作前显式调用
`continuity_resume(root=...)`。

## 0.1.0-alpha.8

### 相比 0.1.0-alpha.7

- 公开标签树相对 `v0.1.0-alpha.7` 的差异为 `22` 个文件（`2` 个新增、`20`
  个修改，`+2,081/-166` 行）；alpha.1 的完整能力清单仍见下方 alpha.7 审计与
  alpha.1 初始条目，以下条目只记录 alpha.8 新增的用户可见变化。

- 新增 `continuity autorun` 与 `continuity_autorun` MCP 工具：checkpoint 已验证且
  权限有效时，同一 Session 自动回到当前 Work；同一 checkpoint 使用本地幂等记录，
  不重复产生 State Event；lease 临近自动 heartbeat，过期按受控 reclaim 换发 claim；
- MCP/插件遇到短暂 transport closed、connection reset 或 timeout 时，在同一项目根
  重试并保持绑定；耗尽重试后返回明确 `failed_gate`；
- attach refresh 后的 successor activation 可以在同一 State Event 原子绑定新的
  canonical source evidence，不再因 evidence 尚未进入 State 而拒绝激活；
- effect intent 资源键现在区分 provider、host、repository、worktree 和 branch，
  同一资源的不同 Session 仍互斥，不同仓库不会互相阻塞；
- public wheel 现在同时安装 `continuity` 和 `continuity-mcp`，Codex plugin 的 MCP
  入口不再依赖用户手工放置宿主脚本；
- source-control 的 push、PR、merge 或 release 权限现在覆盖其必需的本地 commit
  前置动作，但不会扩张为其他外部副作用权限；
- `git tag --list`、`gh release view` 等只读查询不再进入副作用门；
- 同一 Session 的连续副作用操作不再互相冲突，其他 Session 仍受仓库级 intent
  fencing 约束。

### 验证与边界

- 控制面、MCP binding、plugin lifecycle、activation 和 autorun 聚焦测试 `61/61`；
- 脱敏 live snapshot 在同一 MCP Session 中 `continued → already-continued`，重复调用
  不产生 State Event；原项目状态与未通过的外部阻塞均保持不变；
- public smoke/contracts/benchmark `5/5`，wheel/sdist `twine check`、公开隐私扫描、
  Linux/macOS/Windows 安装矩阵和 repository verification 通过；
- alpha.8 仍是预发行版，Docmost connector、Obsidian Canvas/Bases、shared-strong
  一键部署和跨项目 matched token A/B 不构成完成声明。

### 安装

核心包：

```bash
python -m pip install continuity-plane==0.1.0a8
```

Codex plugin：

```bash
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.8
codex plugin add continuity-plane@continuity-plane
```

安装或升级 plugin 后请新建 Session。核心包可以单独使用；plugin 的状态变更只能通过
受控 State MCP 工具提交。

## 0.1.0-alpha.7

### 审计范围

- `v0.1.0-alpha.1` 与 `v0.1.0-alpha.7` 的公开标签树差异为 `28` 个文件：
  `16` 个新增、`12` 个修改、`+10,282/-94` 行；
- 对应开发来源从 alpha.1 候选边界到 alpha.7 标签来源包含 `27` 个提交，按用户可见
  结果归并为安装与发行、现有项目接入、状态与任务生命周期、宿主集成、交付门禁和
  文档治理；
- 公开仓库使用脱敏发行投影，标签历史可能不构成单一直线；功能差异以不可变标签树、
  发行 artifact 和测试结果为准，不以提交数量代替功能证据。

### 本地运行时与 CLI

- 默认 `local-embedded` 继续使用项目内 SQLite，不要求 PostgreSQL、容器、Docmost
  或网络服务；
- CLI 增加并公开 `status`、`attach`、`resume`、`checkpoint`、`work`、`export`、
  `import` 和 `rollback` 生命周期；
- `attach plan/refresh/approve` 可将已有 canonical MASTER/STATUS 以 source hash、
  evidence 和幂等批准接入，源变化会拒绝陈旧 proposal；
- 本地 state bundle 的 export/import/rollback 已实现并通过篡改拒绝、原子替换和
  无状态丢失回滚测试；跨 adapter 的一键 profile switch 仍未提供；
- current-only STATUS projection、bounded resume packet、immutable checkpoint 和
  sticky route apply 共同保存 active Work、首动作、return point、effect watermark
  和已确认输入；
- Work complete、dependency suspend/return transition、idle successor activation 和
  claim heartbeat/reclaim 都在单一 revisioned 边界中刷新并验证 checkpoint，失败时
  不留下半完成状态。

### 项目根、协作与交付门禁

- Git common-dir 将主目录与 sibling worktree 绑定到同一项目状态，避免旁路 Session
  使用另一份 `.continuity/`；
- canonical source 合法变化时，active owner 可在 actor、claim、lease、scope 和
  checkpoint 验证后原子重绑 evidence；
- delivery Work 激活绑定 source、前序 Work、实现 evidence、expected Git head/ref、
  未提交 worktree delta 和精确 effect 集合；
- push、PR、merge、deploy、远端安装和 package publish 在 shell 执行前检查 active
  Work、claim、lease、source、checkpoint 和 scope；
- 本地 `rsync` 不再被误判为远端操作，包含远端端点的传输仍受门禁约束。

### Codex plugin

- 新增公开 marketplace 和 plugin bundle，包含项目根发现、有界状态注入、生命周期
  checkpoint、状态工具和副作用预检；
- 新 Session 只显示一次项目与 authoritative revision，不输出完整 Work、packet
  或原始对话；
- plugin 不直接修改数据库。其写操作只能调用受 authorization、revision/CAS、
  validator、claim 和 checkpoint 约束的 State MCP 工具。

### 发行、文档与验证

- 补齐中英文 README、USAGE、架构、配置、API、场景、benchmark、大型项目视图、
  图形化产品、贡献、安全、品牌和第三方声明；
- 发行编译器输出 Python wheel、source archive、Codex plugin marketplace、
  `SHA256SUMS`、中性模板和隐私扫描后的公开历史；
- public smoke/contracts/benchmark `5/5`、wheel/sdist `twine check`、公开隐私扫描
  `0` 条违规；Linux、macOS 和 Windows 安装/verify/卸载矩阵保持 `18/18`；
- benchmark 仍是匹配场景和脱敏 fixture 的结论。跨项目真实 Session 的 token、
  窗口利用率和每次压缩完成 Work 数尚未形成通用节省率；
- 完整 Docmost connector、Obsidian Canvas/Bases、provider-neutral Context Health
  export 和 shared-strong 一键部署未包含在 alpha.7。

### 从 alpha.1 升级

1. 备份完整 `.continuity/`；
2. 安装 `continuity-plane==0.1.0a7`；
3. 运行 `continuity verify --root .` 和 `continuity doctor --root .`；
4. 已有 canonical MASTER/STATUS 的项目使用 `attach plan` 与 `attach approve`，不要
   用生成模板覆盖原文件；
5. Codex plugin 是 alpha.7 新增的可选安装，不影响只使用核心 CLI 的项目。

### 安装

核心包：

```bash
python -m pip install continuity-plane==0.1.0a7
```

Codex plugin：

```bash
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.7
codex plugin add continuity-plane@continuity-plane
```

安装或升级 plugin 后请新建 Session。核心包可以单独使用；plugin 的状态变更只能通过
受控 State MCP 工具提交。

## 0.1.0-alpha.1

- 使用 Continuity Plane 作为首个公开产品身份；
- 采用 Apache-2.0，并提供 NOTICE 和第三方声明；
- 提供可选品牌规范和静态 `Managed with Continuity Plane` badge；
- 增加 local-embedded 项目初始化和验证 CLI；
- 增加 revisioned state、append-only events、claims、checkpoints 和 replay gates；
- 增加 bounded Execution Packet、Skill 选择、证据 lineage 和检索 receipt；
- 增加协作 claim、通知、handoff 和本地 unattended workflow；
- 提供可复验 benchmark 和隐私门控的公开历史编译器；
- 发布 PyPI 包 `continuity-plane==0.1.0a1`；
- Linux、macOS 和 Windows 安装、verify、卸载通过；本地 state bundle
  export/import/rollback 在 alpha.1 中尚未提供。
