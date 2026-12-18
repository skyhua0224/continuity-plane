# Continuity Plane Alpha55 · 更可靠的执行与所有者问题

本版改进上游故障处理、额度报告和所有者问题流程。报告会优先显示实际账户读数，并将已过重置时间的计数器标记为过期；Codex 会话可通过已安装并信任的 hooks 接收全局规则更新。

This release improves upstream failure handling, quota reports and owner questions. Reports show real account readings first and label counters past their reset time as expired; Codex sessions can receive global rule updates through installed and trusted hooks.

> **升级后请重启 MCP 并重新连接会话。在 Codex 中安装插件后，请信任新 hook 定义。**
> **After upgrading, restart MCP and reconnect sessions. In Codex, install the plugin and trust the new hook definitions.**

### 额度报告

- 额度报告先显示实际账户读数；输出大小有上限，避免大型报告导致失败。计数器超过重置时间后，报告会标明“在重置时已过期”，不把旧读数当作当前余量。
  Quota reports show real account readings first and bound output size to avoid failures on large reports. When a counter's reset time has passed, the report labels it as expired at reset instead of presenting the old reading as current.

### 插件与接入

- 安装并信任 Codex hooks 后，`SessionStart` 和 `UserPromptSubmit` hooks 会向 Codex 会话提供全局规则变更；未安装或未信任 hooks 时，不会通过这些 hooks 注入规则。
  After Codex hooks are installed and trusted, the `SessionStart` and `UserPromptSubmit` hooks deliver global rule changes to Codex sessions. These hooks do not inject rules unless they are installed and trusted.

### 派发与作业

- 主控接续时按 `record_id` 去重；成员自己的获批私有记录优先于同 ID 的共享副本。带来源绑定的共享副本在来源成员撤销、撤回同意、过期或改写其私有记录后停止注入；其他成员仍可接收已评审的仓库副本，旧版无绑定字段的副本仍按仓库数据读取。
  Controller continuation deduplicates by `record_id`; an approved member-private record wins over a shared copy with the same ID. A bound shared copy stops for its source member after private revocation, expiry, consent withdrawal or rewrite; other members may still receive the reviewed repository copy, while older unbound copies remain repository data.
- 记忆的审批和撤销以会话的 `CONTINUITY_ASSIGNEE` 为准，未设置时使用成员身份；`channel` 和会话 ID 只提供记录信息。执行者和评审者不能读取成员私有记忆。使用 `--public-only` 时会跳过调用者自己的带绑定共享副本，但仍读取其他成员的共享副本。记忆不属于项目状态（State）审计，也不提供双时态查询。
  The decision actor is `CONTINUITY_ASSIGNEE`, or the member when it is unset; `channel` and session ID are informational. Workers and reviewers cannot read member-private memory. With `--public-only`, the caller's bound shared copies are skipped while other members' copies remain readable. Memory is separate from State audit and makes no bi-temporal query claim.
- 上游失败会标明来源；某个渠道连续失败时会暂停该渠道的派发。
  Upstream failures identify their source; repeated failures pause dispatch for the affected channel.
- 作业用量记录到实际处理请求的服务提供方和模型；各作业使用独立临时目录，结束后保留 7 天再清理。
  Job usage is attributed to the provider and model that served each request. Job-specific temporary directories are retained for seven days after the job ends.
- 评审确认没有文件变化时跳过完整测试套件；未变化的失败作业不重复验证，同一提交已有通过结果时复用验证。任务和作业列表分块读取，每个 MCP 会话使用一个进程，代码检索由短生命周期子进程完成。
  Reviews skip the full suite when no files changed; unchanged failed jobs are not re-verified, and passing verification at the same commit is reused. Task and job lists are read in chunks, each MCP session uses one process, and code lookup runs in a short-lived child process.
- 交互式所有者面板可显示停滞任务和额度来源，并允许所有者回答问题。外部回答只有在配置投递目标且 relay 正在运行时才会投递至会话；回复可隐藏看板链接。提及图片的问题会打开面板并要求附图；文字客户端可查看文字版，图片也可发送到 Telegram。
  The interactive owner panel shows stuck tasks and quota sources and lets owners answer questions. External answers are delivered to a session only when a target is configured and the relay is running; replies can omit the board link. Questions that name pictures open the panel and require them; text-only clients get a text view, and pictures can be sent through Telegram.
- 长期运行进程限制内存占用；日志截断保留最新输出，并正确区分 HTTP 524 网关错误与 401/403 认证失败。
  Long-lived processes bound memory; capped logs retain the newest output and classify HTTP 524 separately from 401/403 authentication failures.
- 主控会话中记录所有者给出的回答，避免回答只保留在对话里。
  Answers owners give in controller sessions are recorded instead of being left only in chat.

### 升级

```bash
pipx install --force 'continuity-plane==0.1.0a55'
```

升级后重启 MCP 并重新连接会话。在 Codex 中安装插件并信任 hooks，以启用全局规则更新。
After upgrading, restart MCP and reconnect sessions. In Codex, install the plugin and trust its hooks to enable global rule updates.

### 已知限制

Codex 全局规则更新依赖安装并信任插件 hooks，且需要会话触发相应 hook 事件。会话唤醒投递需要配置目标并运行 relay。
Codex global rule updates require installed and trusted plugin hooks, and a session must trigger the relevant hook event. Session wake delivery requires a configured target and a running relay.

完整变更：[CHANGELOG](../CHANGELOG.md) · [发布约定](releases.md)
