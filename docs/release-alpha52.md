# Continuity Plane Alpha52 · 派发、接续与测试可见性增强

本版本提升了多执行者协作的诊断与接续能力：主控可以看见实时状态与唤醒结果，派发失败更容易修复，测试也能在共享资源和远程主机上稳定运行。

This release makes multi-executor collaboration easier to diagnose and resume: controllers can see live state and wake outcomes, dispatch failures explain how to recover, and tests run more reliably across shared resources and remote hosts.

> **升级后请重连 MCP 或新开会话。**
> **Reconnect MCP or start a new session after upgrading.**

### 🧭 派发与主控接续

- 新增账号池账本，按账号区分额度、限流和容量状态，派发时可以说明选择或跳过某一执行者的原因。
  Added an account-pool ledger that classifies quota, rate-limit and capacity state per account so dispatch can explain executor selection and skips.
- 新增主控接管、租约安全和秘密脱敏，接管会话时减少重复占用与敏感信息泄露。
  Added controller takeover, lease safety and secret redaction to reduce duplicate ownership and sensitive data exposure during takeover.
- 唤醒中继现在记录投递判定、失败和重试，并提供经过真实服务链路的测试。
  The wake relay records delivery verdicts, failures and retries, with a test that exercises the live service path.

### 📊 可见性与规则

- 新增状态面板 MCP App，实时展示项目、任务卡、作业步骤与用量。
  Added a status-panel MCP App with live project, card, job-step and usage views.
- 新增派发摩擦诊断，让规则投递、项目注册与执行者派发失败给出更可操作的原因。
  Added dispatch-friction diagnostics with actionable reasons for rule delivery, project registration and worker dispatch failures.
- 新增 `writing` 规则包、`copy` 领域三版文案任务标记和最终报告写作质量检查；警告会写入任务卡、报告、CLI、MCP 与网页看板。
  Added the `writing` rule pack, three-variant `copy` tasks and final report writing checks; warnings flow into cards, reports, CLI, MCP and the board.

### 🧪 测试与远程运行

- 并行测试套件共享主机级进程上限，支持 `--host-slots` 和 `CONTINUITY_TEST_SLOTS`。
  Parallel test suites share a host-wide process limit through `--host-slots` and `CONTINUITY_TEST_SLOTS`.
- `tools/run_tests_remote.py` 可选择低负载主机运行工作树测试，并在断线时切换节点。
  `tools/run_tests_remote.py` selects a low-load host for working-tree tests and moves to another host after a disconnect.

### ⚠️ 已知限制

- 远程测试的 `tests.test_m7_05_affected_test_selection_benchmark` 可能因远程主机的 Python 补丁版本与固定回执不一致而失败。
  The remote `tests.test_m7_05_affected_test_selection_benchmark` may fail when the remote host's Python patch version differs from the pinned receipt.

### 升级

```bash
pipx install --force 'continuity-plane==0.1.0a52'
```

完整变更：[CHANGELOG](../CHANGELOG.md) · [发布约定](releases.md)

