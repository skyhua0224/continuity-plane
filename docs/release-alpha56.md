# Continuity Plane Alpha56 · 主控记得住决定，聊天里可直接点选

主控现在会记住所有者定过的事，换会话或压缩后仍能看到，也能搜索。支持 MCP Apps 的宿主可以在聊天里直接点选和填写。本版还减少了对主控的打扰，并修复唤醒丢失和大收件箱读取问题。

Controllers now remember what the owner decided, see it again after a new session or a compaction, and can search it. Hosts with MCP Apps can show answers to click and fill in right in the chat. This version also interrupts controllers less and fixes lost wakes and reading of large inboxes.

> **升级后请重启 MCP 并重新连接会话。升级前请先看下面三项行为变化。**
> **After upgrading, restart MCP and reconnect sessions. Read the three changes below first.**

### 升级前必读

- **行为变化：** 执行者正常退出不再等于提交评审。须调用 `continuity_report_final` 或 `continuity_review_request`，或把卡片改为 `ready-for-review`；否则卡片保持 `active` 并提示主控。
  **Changed:** a worker that exits normally no longer counts as submitted. It must call `continuity_report_final` or `continuity_review_request`, or set the card to `ready-for-review`; otherwise the card stays `active` and the controller is told.
- **行为变化：** 执行者和评审者用 `continuity_ask_owner` 提的问题默认先交给主控，不直接打扰所有者。用 `context-set --worker-owner-questions off` 恢复直接提问。
  **Changed:** questions that workers and reviewers ask with `continuity_ask_owner` go to the controller first. Use `context-set --worker-owner-questions off` to let them ask the owner directly.
- **行为变化：** 只有评审卡自动带评审要求，包括 `review` 卡和 `continuity_review_request` 开的卡；其他 `scout` 卡只收到自己的任务内容。
  **Changed:** only cards that review something receive the review instruction automatically: `review` cards and those opened by `continuity_review_request`. Other `scout` cards get just their own task.

### 记忆

- 项目记忆：主控用 `continuity_remember` 或 `continuity memory project` 记录、查询和取代所有者的决定，会话开始和压缩后看到不超过 2.5 KB 的摘要；附带整理稿导入器。主控的工具清单增加约 0.9 KB，执行者不列出该工具。
  Project memory: controllers record, look up and replace the owner's decisions with `continuity_remember` or `continuity memory project`, see a summary of at most 2.5 KB at start and after compaction, and can import a curated list. The controller tool list grows by about 0.9 KB; workers are not listed the tool.
- 项目记忆搜索：`continuity memory project search` 同时查找决定、面板回答和已保存的所有者消息，仍有效的决定排在前面。
  Project memory search: `continuity memory project search` looks through decisions, panel answers and stored owner messages, with decisions still in force first.
- 可按项目保存所有者在主控会话里输入的消息（`continuity memory project capture --on`）。默认关闭；保存前遮盖识别出的密码和令牌。遮盖按规则识别，不能保证找出每一个。
  A project can store the messages its owner types into controller sessions (`continuity memory project capture --on`). Off by default; recognised passwords and tokens are masked before storage. Masking works by rules and cannot promise to find every one.

### 聊天与面板

- 聊天里的交互式回答：主控用 `continuity_present_answer_ui` 显示表格、图表、对比和表单，所有者可直接回答问题、修改卡片或让主控开始下一轮。每个按钮旁写明将执行的操作；页面 24 小时后失效。宿主须支持 MCP Apps，否则显示文字。
  Interactive answers in chat: controllers use `continuity_present_answer_ui` to show tables, charts, comparisons and forms, where the owner can answer a question, edit a card or start the next round. Every button states what it will do; a page expires after 24 hours. The host must support MCP Apps, otherwise text is shown.
- 状态面板在对话回合之间可继续刷新（需配置宿主能访问的 HTTPS 看板地址），并显示卡片的收尾结果。
  The status panel can keep refreshing between turns (needs an HTTPS board address the host can reach) and shows how each card closed.

### 派发与作业

- 作业记录停止原因和实际回答的模型；模型拒绝回答时不算完成。
  Jobs record why they stopped and which model answered; a refusal does not count as completion.
- `worker verify` 在作业自己的工作树里重跑收尾检查，`worker verify-stop` 停止正在运行的检查。
  `worker verify` repeats the closing checks in the job's own worktree; `worker verify-stop` stops a running check.
- 派发会提示没有进入任务分支的提交，避免成果留在别处。
  Dispatch reports commits that never reached the task branch, so work is not left behind.
- 完整性扫描标出提交里删除、跳过或放宽测试的改动，只提醒不拦截；`context-set --integrity-scan-mode off` 可关闭。
  The integrity scan marks commits that delete, skip or loosen tests. It only warns; turn it off with `context-set --integrity-scan-mode off`.

### 减少打扰

- 项目可开启 `worker external-wait`：执行者只是在等队列续跑时不唤醒主控；漏登记、失败、等待过久，以及本卡有主控未读消息时仍唤醒。`--activated-pattern` 可识别队列激活后改写的行，再保留最多 30 分钟。默认关闭。
  Projects can enable `worker external-wait`: a job end that only waits for a queued resume does not wake the controller; missing registration, failure, overlong waits and unread messages to the controller about the card still do. `--activated-pattern` recognises the line a queue rewrites on activation and keeps the hold up to 30 more minutes. Off by default.

### 隔离与清理

- 防误杀（worker kill guard）：可让 Linux 子控只能结束自己启动的进程，需要 Landlock ABI 6。默认关闭；按任务卡、项目、环境变量的顺序决定。开启后 `sudo` 等提权程序失效，也读不到其他进程的部分信息；经 `ssh` 转到另一台机器的命令不受保护。
  Worker kill guard: Linux workers can be limited to ending only the processes they started; needs Landlock ABI 6. Off by default; the card, then the project, then the environment variable decide. When on, `sudo` and similar helpers stop working and some details of other processes cannot be read; commands sent to another machine over `ssh` are not covered.
- 可为每个作业限制内存（`context-set --worker-memory-max` 等，使用 systemd）。systemd 不可用时照常运行并记录；因内存超限结束的作业单独分类。
  Each job can have a memory limit (`context-set --worker-memory-max` and related options, through systemd). Without systemd the job runs as before and this is recorded; jobs ended by the limit have their own failure class.
- `continuity storage remote-gc` 预览执行主机上已用完的 Git 工作树，加 `--apply` 才移除。有未提交改动、未保存提交、占用进程或未关闭卡片的工作树一律保留。
  `continuity storage remote-gc` previews finished Git worktrees on an execution host and removes them only with `--apply`. Worktrees with uncommitted changes, unsaved commits, a running process or an open card are always kept.
- 控制者令牌可用 `--controller-token-file` 从私有文件读取，不再出现在命令行和远程命令里。
  Controller tokens can be read from a private file with `--controller-token-file`, so they no longer appear in command lines or remote commands.

### 修复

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

### 升级

```bash
pipx install --force 'continuity-plane==0.1.0a56'
```

升级后重启 MCP 并重新连接会话。使用 Codex 插件时，把 marketplace 的 `--ref` 改为 `v0.1.0-alpha.56` 并更新插件，再信任新的 hook 定义。
After upgrading, restart MCP and reconnect sessions. With the Codex plugin, change the marketplace `--ref` to `v0.1.0-alpha.56`, update the plugin and trust the new hook definitions.

### 已知限制

- 防误杀不覆盖 `systemctl --user`、`systemd-run`、`docker` 和 `ssh`，也不覆盖在另一台机器上运行的命令。
  The kill guard does not cover `systemctl --user`, `systemd-run`, `docker` or `ssh`, nor commands that run on another machine.
- 在一秒内结束的作业，偶尔会先被报告为“进程已丢失”。以作业记录为准。
  A job that ends within a second is sometimes first reported as a lost process. The job record is right.
- 子控的音频和视频输入仍未证实能送达模型，不要依赖。
  Audio and video input for workers is not proven to reach the model; do not rely on it.

完整变更：[CHANGELOG](../CHANGELOG.md) · [发布约定](releases.md)
