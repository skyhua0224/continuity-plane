# Continuity Plane Alpha43 · 改动管不了评判它的规则，派发方亲自验证

Alpha43 adds a verification gate: the rules a change is judged by come from the integration branch, the dispatcher runs the checks itself, and a review counts only for the commit it read. It also fixes commit fetch-back for wrapper-launched executors and makes worker jobs stoppable.

Alpha43 新增验证门禁：评判一次改动的规则只从集成分支读取，派发方亲自跑检查，审查只对它看过的那个提交有效。同时修好了经包装脚本启动的执行器的提交取回，并且可以停掉正在跑的 worker。

### 🛡️ 验证门禁 · Verification gate

- 仓库根的 `continuity-checks.toml` 写受保护路径、验证命令和按 diff 触发的审查清单，只从集成 ref 读取；worker 分支里的同名文件不算数。
  `continuity-checks.toml` at the repository root lists guarded paths, verify commands and a diff-triggered review checklist. It is read only from the integration ref; the copy on a worker's branch never counts.
- worker 修改、删除或改名了已有的测试、CI 或代理规则时，卡片上记下这些文件，主控用 `task update --accept-check-changes "原因"` 接受后才算过关；新增测试不受限。
  When a worker modifies, deletes or renames existing tests, CI or agent rules, the card records the files and the controller accepts them with `task update --accept-check-changes "reason"`; new tests are not restricted.
- job 结束、提交取回后，派发方在 worker 的 checkout 里运行验证命令，记为 `dispatcher-observed`；worker 自报的结果保留但不满足门禁。`worker report` 与 `task show` 显示印记，例如 `2/2 checks passed (dispatcher)`。同一张卡在三个不同提交上都验证失败时，再次派发需要人来决定。
  After a job ends and its commits are fetched back, the dispatcher runs the verify commands in the worker's checkout and records them as `dispatcher-observed`; the worker's own claims are kept but do not satisfy the gate. `worker report` and `task show` print the stamp, for example `2/2 checks passed (dispatcher)`. After three failures at three different commits, dispatching the card again needs a person.
- 审查绑定被审的提交并附上 diff 命中的清单条目；卡片换了提交，审查自动过期。
  A review binds to the commit it read and carries the checklist items its diff triggers; when the card moves to a newer commit the review goes stale.
- 门禁默认 `observe`：只记录本该拒绝的情况。`context-set --verification-gate enforce` 后真正拦截，主控可写明理由放行。
  The gate defaults to `observe`, which records what it would refuse. After `context-set --verification-gate enforce` it refuses, and the controller can record a reason to proceed.

### 🛑 停掉卡住的 worker · Stop a stuck worker

- `continuity worker stop --task-id T --reason "…"`（需主控租约）：执行器的进程组先收到 SIGTERM，10 秒后仍未退出则 SIGKILL；job 以 `stopped` 结束，不重试、不算空转轮次，之后可以直接 `worker handoff` 给别的模型。
  `continuity worker stop --task-id T --reason "…"` (controller lease): the executor's process group gets SIGTERM and SIGKILL 10 seconds later; the job ends as `stopped`, is never retried, does not count as an empty round, and can be handed off to another model at once.

### 🔧 修复 · Fixes

- 经包装脚本启动的执行器（脚本的工作目录不在仓库里）此前让监督进程看错了 checkout，提交取回静默失败。现在退回到卡片登记的 worktree，并记录这个目录是怎么找到的；不会去猜子进程所在的目录。
  Executors started through a wrapper script whose own directory is not a checkout made the supervisor observe the wrong directory, so commit fetch-back failed silently. The card worktree is now used instead, with the source recorded; descendant processes are never guessed.
- 后台监督进程不再受调用者所在目录影响：从一份旧的源码 checkout 里派发时，不会再导入那份旧代码；监督进程启动即退出时，派发立刻失败并给出日志行（`failed_gate=runner_start`），卡片不会卡在“已派发”。
  The background supervisor no longer depends on the caller's directory: dispatching from an old source checkout no longer imports that checkout, and a supervisor that exits at start fails the dispatch with its log line (`failed_gate=runner_start`) instead of leaving the card dispatched.
- owner 频道支持 `.gif`（sendAnimation）和 `.mp4`（sendVideo），每个没发出去的附件都会说明文件名和原因。
  The owner channel sends `.gif` (sendAnimation) and `.mp4` (sendVideo), and names every attachment it refused with the reason.
- 基准里按墙钟毫秒判定的延迟门禁，改为与同一次运行里测得的基线比较；机器繁忙不再让测试失败，真实的性能退化仍会失败。wheel 安装测试改为完全离线。
  Benchmark latency gates that compared wall-clock milliseconds now compare against a baseline measured in the same run: a busy host no longer fails them, a real regression still does. The wheel install test runs fully offline.

### 📊 实测 · Measurements

- 用真实的 GLM worker 端到端走了一遍：worker 修 bug 时改了一个已有测试，卡片记下了这个改动；派发方在 worker 的提交上自己跑通了单测；审查绑定该提交并附上命中的清单条目；接受改动、审查通过后，enforce 模式下卡片顺利完成。这次走查找出了上面两个修复。
  An end-to-end run with a real GLM worker: the worker changed an existing test while fixing a bug and the card recorded it; the dispatcher ran the unit tests on the worker's commit itself; the review bound to that commit with the triggered checklist item; after accepting the change and an accepting review the card completed under enforce. The run found the two fixes above.
- 七处延迟门禁在 8 路并行、负载约 15–23 的机器上连续通过；完整源码套件 3,350 项；公开仓库 1,207 项。
  Seven latency gates passed repeatedly with 8 parallel test processes at load 15–23; 3,350 tests in the full source suite; 1,207 in the public repository.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a43'
```

完整变更：[CHANGELOG](../CHANGELOG.md) · [验证门禁](commands.md#验证门禁评判改动的规则不受改动影响)
