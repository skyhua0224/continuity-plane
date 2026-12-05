# Continuity Plane Alpha45 · 每个项目都有话题，唤醒不补发历史

Alpha45 fixes four problems reported by sessions using Alpha44: new projects never got a Telegram topic, the first wake-relay pass resent every past job end, card commands for a project unknown on the current host looked like data loss, and agy 1.5.25 refused the plugin in strict validation.

Alpha45 修复四个使用 Alpha44 的会话报告的问题：新项目一直没有 Telegram 话题；唤醒中继第一次运行时补发所有历史任务结束；在当前主机未登记的项目上执行卡片命令时，看起来像数据丢了；agy 1.5.25 的严格校验拒绝插件。

### 🧵 每个项目一个话题 · A topic for every project

- `notify configure --project all` 让通道跟随所有已登记的项目，包括之后才登记的；每一轮都会发现新项目，话题模式下为它新建话题。可以和具体项目一起写，具体项目排在前面：`--project continuity-plane --project all`。
  `notify configure --project all` follows every registered project, including ones registered later; each pass picks up new projects and, in topic mode, gives each a topic. Combine it with named projects to keep them first: `--project continuity-plane --project all`.

### 🔔 唤醒从现在开始 · Wake-ups start now

- 设置唤醒目标时记录当前事件位置，中继第一次运行从那里开始，不再补发历史上所有任务结束；之前版本设置的目标从最后一次设置处开始。
  Setting a wake target records the current event position and the relay's first pass starts there instead of resending every past job end; a target set by an older version starts at its last setting.

### 🧭 说清楚是哪台主机 · Say which host

- 卡片和目标命令遇到当前主机未登记的项目时直接报 `project_not_registered`，给出数据目录、已登记项目和 `--remote` 的用法，而不是对着空账本说“找不到卡片”；归档已归档的卡会说明它何时归档。
  Card and goal commands for a project the current host does not know fail with `project_not_registered`, the data root, the registered projects and how to use `--remote`, instead of reporting every card as missing against an empty ledger; archiving an archived card says when it was archived.

### 🧩 agy 1.5.25 · agy 1.5.25

- agy 把工具名写成 `mcp_<插件>_<服务>_<工具>` 并限制在 64 个字符以内；检索服务改名为 `search`，给工具名留出余量，严格校验重新通过。测试检查每个工具名都放得下。
  agy names tools `mcp_<plugin>_<server>_<tool>` and caps them at 64 characters; the search server is renamed `search`, leaving room for tool names, and strict validation passes again. A test checks that every tool name fits.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a45'
continuity agy install --scope global   # 重新安装 agy 插件 · reinstall the agy plugin
```

正在运行的 MCP 会话会在下一次调用时原地升级（Alpha44 起）。
Running MCP sessions upgrade in place on their next call (since Alpha44).

完整变更：[CHANGELOG](../CHANGELOG.md)
