# Continuity Plane Alpha53 · 在网页上看进度、回答问题和补充要求

这一版带来全新的网页控制台。在电脑或手机的浏览器里，可以切换项目、查看进度，并直接给执行中的任务补充要求、修改待办、回答问题。

This release adds a new web console. From a desktop or phone browser you can switch projects, follow progress, and directly add instructions, edit the todo list and answer questions.

> **升级后请重启 `continuity web`，并重连 MCP 或新开会话。**
> **Restart `continuity web` after upgrading, then reconnect MCP or start a new session.**

### 🖥️ 网页控制台

- 运行 `continuity web` 后打开 `/console/`，旧看板右上角也有入口。支持中英文、深浅色和手机宽度。
  Run `continuity web` and open `/console/`, or use the link on the classic board. It supports Chinese and English, light and dark, and phone width.
- 进度、受阻和待审数量按全部卡片统计，不受单页上限影响。
  Progress, blocked and review counts cover every card, not only the loaded page.

### ✍️ 在浏览器里操作

- 在运行 Continuity 的机器上执行 `continuity web pair --project-id <项目>`，把配对码填入浏览器，即可补充要求、追问、增改待办、回答或跳过问题。
  Run `continuity web pair --project-id <project>` on the machine that runs Continuity and enter the code in the browser to add instructions, ask follow-ups, edit todos, and answer or skip questions.
- 每次写入都会先预览再确认；断线重试不会重复执行。配对码 5 分钟内有效且只能用一次。
  Every write is previewed and confirmed, and a retry after a lost connection does not run it twice. Codes are valid for 5 minutes and work once.

### 🛰️ 执行与性能

- 执行器可以在另一台 SSH 主机上运行，登录凭据留在那台主机。见[部署说明](deployment.md)。
  An adapter can run on another SSH host, and its login stays on that host. See [deployment](deployment.en.md).
- 作业很多的项目打开更快，大的响应会压缩传输。
  Projects with many jobs open faster, and large responses are compressed.

### ⚠️ 已知限制

- 控制台的主机、会话、额度和设置页尚未接入数据，会如实显示“尚未接入”。
  The hosts, sessions, quota and settings pages are not connected yet and say so.
- MCP 状态面板仍为只读，回答问题会打开控制台。
  The MCP status panel stays read-only; answering a question opens the console.
- 在另一台主机上运行执行器目前只经过模拟 provider 的测试，尚未用真实模型作业验证。
  Running an adapter on another host has been tested with a stand-in provider only, not yet with a real model job.
- 一次配对只对所选项目有效。项目的主控离线时，浏览器写入会被拒绝。
  A pairing covers only the chosen projects. Browser writes are refused while the project's controller is offline.

### 升级

```bash
pipx install --force 'continuity-plane==0.1.0a53'
```

完整变更：[CHANGELOG](../CHANGELOG.md) · [发布约定](releases.md)
