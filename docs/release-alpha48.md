# Continuity Plane Alpha48 · 一步派发、失败诊断与限流后自动续跑

Alpha48 answers what two controller sessions reported after a week of real use: dispatching took several commands and a hand-made worktree, a provider error hid behind `exit:1`, a rate limit stopped the job until someone resumed it, and work done through Claude subagents never reached the cards.

Alpha48 针对两个主控会话一周实际使用的反馈进行改进：简化了多命令派发与手工准备工作区的流程；明确展示隐藏在 `exit:1` 之后的通道报错；遇到限流时支持自动续跑；并将 Claude 原生子代理的工作纳入任务卡记录。

### 🚀 一步派发 · One-step dispatch

- `worker dispatch` 加 `--title/--body` 就会先建卡再派发（MCP `continuity_worker_dispatch` 同样接受 `title`、`body`）；新卡默认是“排队”，不再自动变成“进行中”。
  `worker dispatch --title/--body` creates the card and dispatches it (MCP `continuity_worker_dispatch` takes `title` and `body`); new cards are queued, not active.
- 卡片没有工作区时，派发会自动建分支和 worktree，并按仓库里的 `continuity-worktree.toml`（从集成分支读取）复制或链接依赖与构建产物、执行准备命令；也可以单独运行 `continuity worktree create`。预览只报告路径，续跑和换模型从不新建。
  A card without a worktree gets one at dispatch: branch, worktree, and the dependencies, build outputs and setup commands declared in `continuity-worktree.toml` (read at the integration branch). `continuity worktree create` does the same on its own. Previews only report the path; resume and handoff never create one.
- `worker amend` 给正在运行的 worker 追加需求：写进卡片，worker 下一次调用任何 Continuity 工具时收到；没有在跑的作业时，续跑说明自动带上。
  `worker amend` adds requirements to a running worker: stored on the card and delivered with the worker's next Continuity tool reply; with no running job, the resume continuation carries it.
- 在项目子目录或 git worktree 里也能认出项目；MCP 客户端声明 roots 时，用它的工作目录确定默认项目。
  Projects resolve from subdirectories and linked worktrees; an MCP client that declares roots sets the default project.

### 🧯 失败说清原因，限流自动续跑 · Clear failures, automatic resume

- 作业失败时摘出线路的报错原文（例如 `requires Responses for tool calls`），写进结果、报告、`worker jobs` 和完工通知；接口或模型配置错误单独归为 `provider-config`，给出修复或换模型的命令。
  A failed job carries the provider's own error line in its result, report, `worker jobs` and the wake message; wire-API and model configuration errors are classed `provider-config` with the commands to fix or hand off.
- 遇到限流、容量不足或 6 小时内会恢复的额度用完，作业按恢复时间或退避等待后在原会话自动续跑（默认 3 次，`--auto-resume-attempts`）；等待期间可用 `worker stop` 结束。
  Rate limits, capacity errors and quota resets within 6 hours wait and resume the same session automatically (3 attempts by default, `--auto-resume-attempts`); `worker stop` ends the wait.
- worker 结束时若还留着自己启动的后台工作（未结束的工具步骤、报告里说在等、仍在运行的进程），等它们结束后在原会话续跑，最多 2 次，超过就交回主控（`worker background-policy`）。
  A worker that ends while its own background work is still running is resumed in the same session after that work finishes, at most twice, then handed back to the controller (`worker background-policy`).
- 任务包开头写明卡片、作业编号，以及“你是这张卡唯一的 worker”。
  The task packet states the card, the job and that this worker is the card's only executor.
- `worker jobs` 对运行中的作业显示监督进程和模型进程的进程号、是否还活着、距最后一次输出多少秒、是否在等自动续跑；判断作业是否还活着不必再翻日志。
  For running jobs, `worker jobs` shows the supervisor and model process ids, whether each is alive, the seconds since the last output and any auto-resume wait, so liveness no longer needs the logs.
- 派发不再重复整套加载：在 3,000 张卡、140 万行事件日志的安装上，预览的 CPU 时间从 3.9 秒降到 0.9 秒，正式派发从 3.9 秒降到 1.4 秒，子进程从 21 个降到 12 个；代码索引每次派发只加载一次。高负载的构建机上派发卡十几分钟的情况由此而来。
  Dispatch stops repeating whole-installation work: on a 3,000-card installation with a 1.4M-line journal, preview CPU time drops from 3.9 s to 0.9 s and launch from 3.9 s to 1.4 s, subprocesses from 21 to 12; the code index loads once per dispatch. This is what made a dispatch take over ten minutes on a heavily loaded host.
- worker 通过包装脚本启动时，报告里的仓库事实和提交回收改为读取卡片的工作区，不再读取包装脚本所在的临时目录。
  When a worker starts through a wrapper script, its report's repository facts and the commit fetch-back read the card worktree instead of the wrapper's scratch directory.

### 🗂️ 状态不再断档 · State that keeps up

- Claude Code 的原生子代理每次运行自动生成一张卡，结束时写入它的结论并转为“待审”，标明未经 Continuity 验证；可用 `context-set --native-subagent-cards off` 关闭。
  Each Claude Code native subagent run becomes a card; its final answer is recorded and the card moves to review, marked as not verified by Continuity (`context-set --native-subagent-cards off` turns it off).
- 主控起始包标出交接已过期几天，并附上之后的提交；项目没有配置唤醒目标时，直接给出设置命令。
  The controller start packet flags a stale handoff with the commits since, and gives the wake-relay setup command when no wake target is configured.
- `quota report` 列出每个模型正在运行的作业和最近一次额度、限流、容量或认证错误，查不到剩余额度时如实说明。
  `quota report` lists each model's running jobs and last quota, rate-limit, capacity or authentication error, and says so when the remaining quota is unknown.
- `rules lint` 默认输出 `路径:行号: 级别 [代码] 规则 <id>: 说明; fix: …; why: …`，最后一行汇总。
  `rules lint` prints `path:line: severity [code] rule <id>: message; fix: …; why: …` by default, with a summary line.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a48'
continuity controller wake-relay setup --project-id P   # 在主控会话所在主机，每个项目一次 · once per project on the controller's host
```

完整变更：[CHANGELOG](../CHANGELOG.md) · [一步派发与工作区](commands.md#worker)
