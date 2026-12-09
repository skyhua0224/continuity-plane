# Continuity Plane Alpha49 · 看得见、盯得住、署对名

Alpha49 makes the work visible and keeps it honest: a live web board linked from every controller reply, a sweep that notices dead or crawling jobs, per-job token usage and behaviour warnings, and commits that always carry the project's identity, even when the agent ran on someone else's machine.

Alpha49 让工作看得见、也更可靠：主控每次回复都能附上实时网页看板的链接；巡检会发现死掉或几乎不动的作业；每个作业都有 token 用量和行为提醒；即使代理在别人的电脑上运行，提交也一律署项目自己的身份。

### 🖥️ 网页看板 · The web board

- `continuity web` 是实时只读看板：项目、目标与里程碑进度、正在运行的 worker（模型、进程是否存活、静默多久）、事件流和卡片详情（报告按 Markdown 渲染）。默认只监听本机，`--allow-cidr` 放行的网段访问时不需要令牌，`continuity web service install` 装成常驻服务。不加载外部资源，绝不输出令牌。
  `continuity web` is a live, read-only board: projects, goal and milestone progress, running workers (model, process liveness, silence), the event feed and card details with reports rendered as Markdown. It binds to loopback by default, `--allow-cidr` networks need no token, and `continuity web service install` keeps it running. No external assets; tokens are never served.
- 点开作业可以看它的步骤时间线：从派发到唤醒主控，每一步的起点和耗时按同一比例画出；没有记录到时间的步骤如实标出，不编造。名册和作业详情显示 token 用量、缓存命中率、轮次和失败的工具调用。
  Open a job to see its step timeline, from dispatch to waking the controller, drawn on one scale; steps without a recorded time say so instead of guessing. The roster and job view show token usage, cache hits, turns and failed tool calls.
- 看板运行时，主控通过 MCP 改变状态后，返回里会附一个直达该项目或卡片的 `board_link`，并提示主控在回复末尾附上它。
  While the board runs, MCP calls with which a controller changes state return a `board_link` to the project or card, with a prompt to end the reply with it.

### 🩺 停滞巡检 · The stall sweep

- owner channel 每分钟巡检一次运行中的作业（也可以运行 `continuity worker sweep`）：监督进程已不在的记为丢失并唤醒主控；进程活着但 30 分钟没有输出、等待自动续跑超过 30 分钟，或者跑了一小时仍不断重连容量或限流的，都唤醒主控一次。
  The owner channel sweeps running jobs every minute (or run `continuity worker sweep`): a job whose supervisor is gone ends as lost and wakes the controller; a job silent for 30 minutes, waiting over 30 minutes to auto-resume, or still reconnecting on capacity or rate limits after an hour wakes it once.
- 被主控停掉的作业，此前的容量或限流报错会留在 `quota report` 里。
  A job the controller stopped keeps its capacity or rate-limit signal in `quota report`.

### 🪪 提交身份 · Commit identity

- worker 的提交一律使用项目身份（`continuity identity set`，默认取项目检出的 git 配置）。本机适配器从环境变量直接得到它；作业结束、取回提交之前，凡是本次作业新增、身份不对的提交，都按原有文件树、提交说明和时间重建。`identity alias` 登记同一个人的其他身份，`identity audit` 列出各分支上身份不对的提交。
  Worker commits always carry the project's identity (`continuity identity set`, by default the project checkout's git config). Local adapters receive it through the environment, and before fetch-back every commit the job created under another identity is re-created with the same tree, message and dates. `identity alias` registers other identities of the same person; `identity audit` lists commits with another identity.

### 📊 用量、行为与规则使用 · Usage, behaviour and rule use

- 每个作业结束时记录 token 用量（输入、缓存命中、输出）、轮次和工具调用；`continuity worker usage` 按模型、卡片或执行者汇总。行为提醒（同一命令反复失败、工具调用打转、改了代码没跑测试）写进作业报告，不影响结果。
  Each job records token usage (input, cache hits, output), turns and tool calls; `continuity worker usage` aggregates by model, card or executor. Behaviour warnings (a command failing again and again, a tool loop, changed code with no test run) go into the job report without changing its result.
- `continuity rules usage` 统计 worker 实际读了哪些规则、文档和技能，标出发了很多次却从没人打开过的那些。
  `continuity rules usage` shows which rules, documents and skills workers actually read, and flags those delivered many times but never opened.

### 🤝 共享看板与派活 · Shared board and dispatch

- 同一批（`--batch`）的 worker 可以互相发消息（`continuity board post/read`），消息随下一次工具回复送达。
  Workers in one batch (`--batch`) post to a shared board (`continuity board post/read`); posts reach the others with their next tool reply.
- 模型系列：卡片可用 `--only-family` 限定系列；领域为 `ui` 的卡默认优先 Gemini 和 Claude，明确指定其他系列时附提醒。
  Model families: `--only-family` limits a card; cards in the `ui` domain prefer Gemini and Claude and warn when another family is named.
- 任务包附上风格参照（相关文件最近的提交、同目录最接近的模块）；新增 `humanize-code` 审查规则包（`rules pack enable humanize-code`）；新增 `continuity lint-diff`，按编译器格式标出新增代码里复述代码的注释、原样转发的包装函数、静默吞错、来路不明的大常数、没人调用的函数和几乎重复的函数。
  Task packets carry style anchors (recent commits on the files, the closest sibling modules); a `humanize-code` review rule pack (`rules pack enable humanize-code`); `continuity lint-diff` flags, in compiler format, restating comments, forwarding wrappers, swallowed exceptions, unexplained large constants, unused helpers and near-duplicate functions in added code.

### 🔧 修复 · Fixes

- Codex 启动 MCP 服务时会过滤环境变量，导致 Codex worker 的服务认不出自己在服务哪个作业：追加需求从没送达，worker 还被当成主控。现在服务会从最近的 worker 父进程接过作业变量（不接令牌）。
  Codex starts MCP servers with a filtered environment, so the server of a Codex worker did not know its job: amendments were never delivered and the worker was treated as a controller. The server now adopts the job variables of its nearest worker ancestor (never tokens).
- 已结束作业留下的派发占位会在下次派发时自动释放，不再需要手动清除。
  A dispatch reservation whose attempt already ended is released on the next dispatch instead of needing a manual clear.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a49'
continuity web service install --public-url http://HOST:8765 --allow-cidr 192.168.0.0/16   # 看板 · the board
continuity identity set --project-id P --value "Name <email>"                              # 提交身份 · commit identity
```

完整变更：[CHANGELOG](../CHANGELOG.md) · [命令说明](commands.md)
