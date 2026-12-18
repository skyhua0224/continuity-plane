# Continuity Plane Alpha54 · 网页控制台默认入口与终端配对

Alpha53 中的网页控制台入口不够直观，且配对命令在常规终端中无法正常运行。本版本修复了这两项问题。

The web console in Alpha53 was difficult to locate, and its pairing command failed in a standard terminal. This release fixes both issues.

> **升级后请重启 `continuity web`，并重连 MCP 或开启新会话。**
> **Restart `continuity web` after upgrading, then reconnect MCP or start a new session.**

### 变化

- 网页看板地址现默认打开新控制台，并定位至当前活跃项目。此前生成的项目、任务卡与作业链接仍可正常访问。
  The web board address now opens the new console by default at the active project. Previously issued project, task card and job links remain valid.
- 旧版网页看板移至 `/board/`，仍保留作业时间线；可在任务卡详情页中打开。
  The classic web board moved to `/board/` and retains the job timelines, accessible from task card details.
- 在运行 Continuity 的主机上打开终端并执行 `continuity web pair --project-id <项目>`，即可获取配对码，不再要求主控令牌。通过 SSH 连接时请使用 `ssh -t`。
  Open a terminal on the machine running Continuity and run `continuity web pair --project-id <project>` to obtain a pairing code without a controller token. Over SSH, use `ssh -t`.

### ⚠️ 已知限制

- 每次配对对应一个主控；配对另一主控的项目会替换当前配对。
  Each pairing belongs to one controller; pairing a project owned by another controller replaces the current pairing.
- 项目的主控离线时，无法配对，也无法从浏览器执行写入操作。
  While a project's controller is offline, pairing and browser writes are refused.
- 控制台的主机、会话、额度与设置页面尚未接入数据。
  The hosts, sessions, quota and settings pages are not connected yet.

### 升级

```bash
pipx install --force 'continuity-plane==0.1.0a54'
```

完整变更：[CHANGELOG](../CHANGELOG.md) · [发布约定](releases.md)
