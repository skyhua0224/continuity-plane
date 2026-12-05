# Continuity Plane Alpha44 · 卡片能清理，目标看得见，升级不断线

Alpha44 gives each project a terminal board, cards that can be closed, archived and bulk-cleaned, and a structured goal with milestones in place of a MASTER document nobody updated. Running agent sessions now pick up an upgrade in place, without reconnecting.

Alpha44 给每个项目一个终端看板：卡片可以关闭、归档和批量清理，结构化的目标与里程碑取代了没人更新的 MASTER 文档。正在运行的智能体会话升级时原地换新，不用重连。

### 🗂️ 看板 · The board

- `continuity board`（可选依赖 `continuity-plane[tui]`）：左边项目，中间目标、里程碑进度和卡片表，右边卡片详情——报告标题、验证印记、门禁缺口、审查状态。键盘就能验收、关闭、重开、改优先级、挂里程碑、归档和批量关闭（先预览数量再确认）。
  `continuity board` (optional `continuity-plane[tui]`): projects on the left, the goal with milestone progress and the card table in the middle, the selected card's report headings, verification stamp, gate gaps and review state on the right. Keys accept, close, reopen, prioritise, attach to a milestone, archive and bulk-close (preview the count, then confirm).
- 3,003 张卡的账本 0.44 秒打开；真实的 2,854 张卡账本 0.16 秒加载。
  A 3,003-card ledger opens in 0.44 s; a real 2,854-card ledger loads in 0.16 s.

### 🧹 卡片清理 · Cleaning up cards

- `task close --kind stale|duplicate|wont-do|obsolete --reason …` 带原因关闭，`task reopen` 重开；运行中的卡先用 `worker stop`。
  `task close --kind stale|duplicate|wont-do|obsolete --reason …` closes a card with a reason and `task reopen` brings it back; stop a running card with `worker stop` first.
- `task archive` 把已结束的卡移到按月的存档文件，账本只留精简索引；归档的卡随时能 `task show`，依赖它的卡照常就绪。2,000 张卡归档用时约 0.05 秒。
  `task archive` moves ended cards into monthly archive files and keeps a compact index; an archived card stays readable with `task show` and still satisfies dependencies. Archiving 2,000 cards takes about 0.05 s.
- `task bulk-close` 按状态、多久没更新、指派人或标题筛选，默认只预览，`--apply` 才执行，每批一个批次号。
  `task bulk-close` filters by status, age, assignee or title, previews by default and applies with `--apply`, stamping one batch id.

### 🎯 项目目标 · Project goals

- 每个项目一个总目标加有序里程碑（`continuity goal …`），卡片用 `--milestone` 挂上，进度按卡片自动计算，关闭的卡不计入。主控起始包和 worker 提示多一行目标与当前里程碑。`goal import-master` 可以把旧的 MASTER.md 迁移过来一次。
  One goal and ordered milestones per project (`continuity goal …`); cards attach with `--milestone` and progress is counted from them, closed cards excluded. The controller start packet and worker prompts carry one goal line. `goal import-master` migrates an old MASTER.md once.

### 🔁 升级不断线 · Upgrades without reconnecting

- MCP 服务发现安装的版本变了，就原地换成新版本（POSIX）：会话的连接、进程号和状态都保留，触发的那次调用由新代码回答，并通知宿主重新拉取工具列表。以前要等宿主重连，有的宿主还会把服务标成失败。
  An MCP server that sees a newer installed version replaces itself in place (POSIX): the session's connection, process id and state survive, the triggering call is answered by the new code, and the host is told to refetch its tools. Before, the session had to wait for the host to reconnect, and some hosts left the server marked failed.

### ✂️ 更少的上下文 · Less context

- `rules retire` 停止投递过时或重复的规则并保留历史；MCP 服务说明更短，保留了"在模型外等待、不要循环轮询"的提醒。
  `rules retire` stops delivering an obsolete or duplicated rule and keeps its history; the MCP server instructions are shorter and keep the advice to wait outside the model instead of polling in a loop.
- 文本读写必须写明编码（ruff `PLW1514`），在 CI 中检查。
  Text I/O must name its encoding (ruff `PLW1514`), checked in CI.

### 🔧 修复 · Fixes

- `worker stop` 等监督进程收尾完才返回，紧接着的 `worker handoff` 不再被拒绝；已退出未回收的进程不再被当成仍在运行。
  `worker stop` returns after the supervisor finishes, so the `worker handoff` that follows is no longer refused; an exited but unreaped process no longer counts as running.

### 📊 测试 · Tests

- 完整源码套件 3,376 项；公开仓库 1,227 项。
  3,376 tests in the full source suite; 1,227 in the public repository.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a44'
pipx inject continuity-plane textual   # 看板 · for the board
```

完整变更：[CHANGELOG](../CHANGELOG.md) · [看板](commands.md#看板tui)
