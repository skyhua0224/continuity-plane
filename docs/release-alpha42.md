# Continuity Plane Alpha42 · 一条命令接上主控唤醒，事件游标不会走丢

Alpha42 follows the first field use of Alpha41 by another controller: waking a controller session now takes one command run inside that session, and a worker-event cursor can no longer silently point past the newest event.

Alpha42 根据另一位主控实际使用 Alpha41 的反馈做了两处改进：在主控会话里运行一条命令就能接上任务结束唤醒；worker 事件游标不会再悄悄指到最新事件之后。

### 📣 一条命令接上唤醒 · Wake-up in one command

- 在主控所在的 T3 会话里运行 `continuity controller wake-relay setup --project-id P --remote STATE_HOST --remote-root /path --owner OWNER --token TOKEN`。它读取本会话的 `T3CODE_THREAD_ID`，用 `t3 thread show` 确认线程存在，在状态主机上登记目标，以 `t3` 的绝对路径安装常驻 relay，最后给本线程发一条“已连接”的测试消息。线程不存在、`t3` 找不到或缺少线程时，错误会说明怎么改。
  Run `continuity controller wake-relay setup --project-id P --remote STATE_HOST --remote-root /path --owner OWNER --token TOKEN` inside the controller's T3 session. It reads the session's `T3CODE_THREAD_ID`, checks the thread with `t3 thread show`, registers the target on the state host, installs the relay service with the absolute `t3` path, and sends this thread one "connected" test message. An unknown thread, a missing `t3` or no thread at all is reported with the fix.
- `worker completion-hook` 的说明现在指向这条命令：completion-hook 只启动本机命令，叫醒主控会话用 wake-relay。
  The `worker completion-hook` docs now point to it: completion-hook only starts a local command, and wake-relay wakes the controller session.

### 🔖 游标不会走丢 · Cursors that cannot get lost

- `worker events --since head` 直接从当前开始并返回当前游标，不必从 0 翻到头。
  `worker events --since head` starts at the present and returns the current cursor at once, with no paging from 0.
- 显式给出的游标大于最新事件时被拒绝（`failed_gate=cursor_ahead`），错误里给出当前头，不再原样返回让监视器永远收不到事件；消费者保存的游标大于最新事件（变更记录被替换）时从当前头继续，并在结果里写 `cursor_reset`。MCP `continuity_events_wait` 同样处理。
  An explicit cursor beyond the newest event is refused (`failed_gate=cursor_ahead`) with the current head in the error, instead of being echoed back so a monitor never receives an event; a saved consumer cursor beyond the newest event (a replaced change log) continues from the head and reports `cursor_reset`. MCP `continuity_events_wait` does the same.

### 📊 实测 · Measurements

- 在真实的 T3 会话里运行 `wake-relay setup`（状态在另一台主机）：读出本会话线程、确认存在、经 SSH 在状态主机登记，测试消息经 `t3 thread send` 送进了这个会话。连同 Alpha41 的跨机器投递测试，任务结束到会话收到消息的每一步都已在真实环境里走过。
  `wake-relay setup` run in a real T3 session with the state on another host: it read the session's thread, checked it, registered it on the state host over SSH, and the test message reached the session through `t3 thread send`. With the Alpha41 cross-machine delivery test, every step from a job's end to the session has run for real.
- 早退出的任务（启动即认证失败）同样记录运行环境：启动时与进程内的采样、调度类和需求检查都在任务记录里。
  A job that exits at once (an authentication failure at start) records its runtime environment too: the launch and in-process samples, the scheduling class and the requirement check are in the job record.
- 完整源码套件 3,252 项；公开仓库 1,115 项。
  3,252 tests in the full source suite; 1,115 in the public repository.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a42'
# 在主控会话里 · inside the controller session
continuity controller wake-relay setup --project-id P --remote STATE_HOST --remote-root /path/to/project --owner OWNER --token TOKEN
```

完整变更：[CHANGELOG](../CHANGELOG.md) · [控制者唤醒](commands.md#控制者唤醒)
