# Continuity Plane Alpha41 · 任务一结束就叫醒主控，派发按渠道和账号管住

Alpha41 makes dispatch dependable for a controller that runs many workers: the controller is woken when a job ends, no ended job is missed across restarts, capacity and quota are managed per channel and per account, and every dispatch is checked for an isolated worktree, real progress and the environment the card needs.

Alpha41 让同时管很多 worker 的主控用得放心：任务一结束就叫醒主控，重启也不漏掉已结束的任务；并发和额度按渠道、按账号管理；每次派发都检查独立工作树、是否真有进展，以及卡片需要的运行环境。

> **行为变化：派发默认要求独立工作树。** 卡片没写 worktree、写的是项目主检出，或者不是 Git 的 linked worktree，派发都会被拒绝，错误里给出可以直接执行的 `git worktree add …` 命令。不需要隔离的项目用 `continuity collaboration context-set --project-id P --worker-checkout-policy any-checkout` 退出。续跑以前记录在主检出里的旧任务也会被拒，先给卡片设好 worktree。
> **Behavior change: dispatch requires an isolated worktree by default.** A card with no worktree, with the project checkout, or with a directory that is not a linked Git worktree is refused, and the error gives the `git worktree add …` command to run. Projects that do not need isolation opt out with `continuity collaboration context-set --project-id P --worker-checkout-policy any-checkout`. Resuming an old job recorded in the project checkout is refused until the card has a worktree.

### 📣 任务结束就叫醒主控 · The controller is woken when a job ends

- `controller wake-target set` 登记主控会话（T3 线程或一条命令），`controller wake-relay` 把每个结束的任务投递过去：成功记 `controller.wake-delivered`（含从任务结束算起的延迟），失败记 `controller.wake-failed` 并退避重试，同一任务只投递一次。worker 收尾只写一条事件，从不等待投递。
  `controller wake-target set` registers the controller session (a T3 thread or a command) and `controller wake-relay` delivers each ended job to it: success is `controller.wake-delivered` with the latency from the job's end, failure is `controller.wake-failed` with backoff retries, and each job is delivered once. Worker teardown only appends an event and never waits for delivery.
- 主控在另一台机器上时，relay 在主控机器上运行，用 `--remote` 经 SSH 读写状态主机，投递在本地完成；`wake-relay service install` 让它登录后常驻。
  When the controller is on another machine, the relay runs there and reads and writes the state host over SSH with `--remote`, delivering locally; `wake-relay service install` keeps it running after login.
- 执行什么由 relay 所在主机决定：relay 只用自己的 `--t3-executable`，命令型目标要用 `--allow-command-targets` 启动才会执行。状态主机上的目标被改，也不能让主控机器运行别的程序。
  The relay host decides what runs: it uses its own `--t3-executable`, and runs command targets only when started with `--allow-command-targets`. A changed target on the state host cannot make the controller machine run another program.

### 🔖 重启也不漏 · Nothing is missed across restarts

- `worker events --consumer NAME --wait SECONDS` 把读到哪里存在 Continuity 里：等待进程被杀、SSH 断开或后台时限到了，重启后用同一个名字接着读，期间结束的任务一条不少。只返回状态变化（job、task、模型、旧/新状态、failure_class、时间），不含心跳；没有变化时等待几乎不占 CPU。MCP `continuity_events_wait` 同样支持。
  `worker events --consumer NAME --wait SECONDS` keeps the read position in Continuity: after a killed waiter, a dropped SSH session or a background time limit, the same name resumes and no ended job is lost. It returns status changes only (job, task, model, old and new status, failure_class, time), not heartbeats, and a quiet wait uses almost no CPU. MCP `continuity_events_wait` supports the same.
- 新消费者从当前开始，用 `--since 0` 读历史；批次超过输出上限时分段返回（`truncated: true`），下一次接着读。
  A new consumer starts at the present, `--since 0` reads the history, and a batch over the output limit arrives in pieces (`truncated: true`).

### 🚦 按渠道、按账号管容量和额度 · Capacity and quota per channel and per account

- 渠道（gpt、glm、deepseek、grok、gemini、agclaude、claude…）由执行器推导，也可以用 `worker configure --channel` 声明；`controller host-capacity --channel-limit gpt=5 --model-limit sol=3` 按主机跨项目计数，超出时拒绝并说明占用，队列里的请求等名额。可以替代外部的渠道闸门脚本，文档里有迁移命令。
  Channels (gpt, glm, deepseek, grok, gemini, agclaude, claude…) are derived from the executor or declared with `worker configure --channel`; `controller host-capacity --channel-limit gpt=5 --model-limit sol=3` counts across projects on the host, refuses with the current use when full, and queued requests wait for a slot. It replaces external channel-gate scripts; the docs include the migration commands.
- 共用一个账号的执行器用 `worker configure --account NAME` 标在一起：任一个额度耗尽，同账号的全部执行器一起暂停，到重置时刻自动恢复，事件里写明原因。
  Executors sharing an account are labelled with `worker configure --account NAME`: when one exhausts its quota, every executor of that account pauses, and all resume at the reset time with the reason in the event.

### 🛡 派发前的检查 · Checks before a worker starts

- 空转拦截：同一张卡连续两轮没有新提交、没有新的验证记录、汇报里也没有新数字或证据文件，第三次续跑被拒，并列出每一轮的依据；`--force --force-reason` 越过并记录原因。被额度、限流、网关等中断的尝试不算一轮。
  Empty rounds: when two attempts in a row add no commit, no verification record and no new number or evidence file, the third resume is refused with the basis of each round; `--force --force-reason` overrides with the reason recorded. Attempts stopped by quota, rate limits or gateways are not rounds.
- 运行环境：每个任务在 worker 进程里记录调度类、nice、ionice、cgroup、CAP_NET_ADMIN 和能否创建 netns；卡片用 `--requires normal-sched --requires netns` 声明需求，派发时不满足就警告（或按设置拒绝），启动后被降级也会记录。
  Runtime environment: each job records the scheduling class, nice, ionice, cgroup, CAP_NET_ADMIN and whether a network namespace can be created, sampled in the worker process; a card declares `--requires normal-sched --requires netns`, dispatch warns (or refuses, by setting) when they are not met, and a demotion after start is recorded.

### 📦 worker 的提交自动取回 · Worker commits come back to the repository

- worker 汇报或任务结束时，卡片分支和汇报里提到的提交自动 fetch 进项目仓库的 `refs/continuity/<task>/<job>`，能快进时同时更新卡片分支，并用 `git cat-file -e` 校验；失败写进汇报和事件。只 fetch，不 push，不碰工作区和当前分支。
  When a worker reports or a job ends, the card branch and the commits named in the report are fetched into `refs/continuity/<task>/<job>` of the project repository, the card branch is fast-forwarded when safe, and each commit is checked with `git cat-file -e`; failures go into the report and the events. It only fetches: no push, and the working tree and current branch are untouched.

### 📱 其他 · Also

- 回复带截图的 owner 卡：转发内容带卡片 ID、消息 ID、标题和截图说明，并送到原卡发送方。
  A reply to an owner card's screenshot carries the card ID, message ID, title and caption, and reaches the card's sender.
- GLM 指当前最新一代（现在是 GLM-5.4），GLM Flash 单独成族，额度和冷却分开计算。
  GLM names the current generation (now GLM-5.4); GLM Flash is its own family with separate quota and cooldowns.

### 📊 实测 · Measurements

- 跨机器唤醒：状态和 worker 在一台机器，relay 在另一台，经 SSH：30 秒空任务结束后 1.28 秒投递，第一次就成功；目标不可达时记 3 次 `wake-failed`，恢复后第 4 次送达。
  Cross-machine wake, state and worker on one host and the relay on another over SSH: a 30-second empty job was delivered 1.28 s after it ended on the first attempt; with the target unreachable, three `wake-failed` events were recorded and delivery succeeded on the fourth attempt after recovery.
- 持久游标：在真实数据上，新消费者从当前开始，历史分段读完；无变化等 5 秒只用 0.1 秒 CPU（基本是 Python 启动）。
  Durable cursor on real data: a new consumer starts at the present, the history reads in pieces, and a quiet 5-second wait used 0.1 s of CPU, mostly Python start-up.
- 运行环境：在被 ananicy 设为 SCHED_IDLE 的真实环境里，声明 `normal-sched` 的卡得到明确警告，任务记录里能看到采样值。
  Runtime environment: in a real environment that ananicy had set to SCHED_IDLE, a card declaring `normal-sched` got a clear warning and the job record shows the samples.
- 完整源码套件 3,245 项；公开仓库 1,108 项。
  3,245 tests in the full source suite; 1,108 in the public repository.

### ⚠️ 已知限制 · Known limits

- 投递到真实 T3 线程只用替身验证过（发到别人的线程会进入对方的对话）；launchd 与 Windows 的 relay 服务只有代码级覆盖。
  Delivery to a real T3 thread was verified with a stand-in only, since sending to someone's thread enters their conversation; the launchd and Windows relay services are covered at code level only.
- 运行环境在 Linux 以外采不到的字段记为 unknown；需求声明暂时只能用命令行，MCP 的任务工具还不能声明。
  Outside Linux, fields that cannot be sampled are recorded as unknown; requirements are declared from the command line only, not yet from the MCP task tools.
- 多台机器的时钟不同步时，跨机器的事件时间会有偏差；延迟按状态主机的时钟计算。
  When machine clocks drift, cross-machine event times drift too; latencies use the state host's clock.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a41'
# 主控所在机器：登记目标并常驻 relay · on the controller host
continuity controller wake-target set --project-id P --type t3-thread --thread THREAD_ID
continuity controller wake-relay service install --project-id P --remote STATE_HOST --remote-root /path/to/project --t3-executable "$(command -v t3)"
```

升级后重启通知通道（`continuity notify service install`），并重连 MCP 或新开会话。
After upgrading, restart the owner channel (`continuity notify service install`) and reconnect MCP or start a new session.

完整变更：[CHANGELOG](../CHANGELOG.md) · [命令与工具参考](commands.md) · [控制者唤醒](commands.md#控制者唤醒)
