# Continuity Plane Alpha54 · 打开网址就是新控制台

Alpha53 的新控制台不好找，配对命令在普通终端里也用不了。这一版修好了这两点。

The new console in Alpha53 was hard to find, and its pairing command failed in a normal terminal. This release fixes both.

> **升级后请重启 `continuity web`，并重连 MCP 或新开会话。**
> **Restart `continuity web` after upgrading, then reconnect MCP or start a new session.**

### 变化

- 看板网址现在直接打开新控制台，并进入正在干活的项目。以前发出的项目、卡片和作业链接仍然有效。
  The board address opens the new console, at the project where work is running. Project, card and job links sent earlier still work.
- 旧看板移到 `/board/`，作业时间线仍在那里；卡片详情里可以直接打开。
  The classic board moved to `/board/` and still holds the job timelines, which card details now link to.
- 在运行 Continuity 的机器上打开终端，执行 `continuity web pair --project-id <项目>` 就能拿到配对码，不再需要控制者令牌。通过 SSH 时用 `ssh -t`。
  Open a terminal on the machine that runs Continuity and run `continuity web pair --project-id <project>` to get a code. The controller token is no longer needed. Over SSH, use `ssh -t`.

### ⚠️ 已知限制

- 一次配对对应一个主控；配对另一个主控的项目会替换当前配对。
  A pairing belongs to one controller; pairing a project of another controller replaces it.
- 项目的主控离线时，无法配对，也不能从浏览器写入。
  While a project's controller is offline, pairing and browser writes are refused.
- 控制台的主机、会话、额度和设置页尚未接入数据。
  The hosts, sessions, quota and settings pages are not connected yet.

### 升级

```bash
pipx install --force 'continuity-plane==0.1.0a54'
```

完整变更：[CHANGELOG](../CHANGELOG.md) · [发布约定](releases.md)
