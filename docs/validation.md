# 当前能力、实测与已知限制

[English](validation.en.md) · [工作流](workflows.md) · [历史实验](benchmarks.md)

范围：Alpha56（`0.1.0a56`）。证据分为本轮合成 CLI、已有自动回归、匿名使用反馈和未覆盖项，不能互相替代。

## 本轮可复现实测

Alpha27 已用本机 tea 0.15.0／HTTPS Gitea 1.24.7 双合成账号私有仓库验收；Alpha36 未另建真实 Gitea 现场，协作相关变化由合成回归覆盖。下方采用者脚本在仅安装 Alpha56（`0.1.0a56`）包的新持久 venv 与全新工作目录中运行；receipt 只含允许公开的合成聚合数据，完整发行构建仍以 tag CI 为准。

运行公开脚本；使用一个**新建、空的持久目录**，不指向自己的注册表或 provider profile：

```bash
python examples/verify_adopter_workflows.py --workspace /path/to/new-persistent-fixture --cli /path/to/continuity
```

源码开发树中的脚本位于 `public/examples/`；公开 checkout 位于 `examples/`。脚本保留工作目录，不删除原有数据。它创建合成 Git 仓库、独立注册表和 Python 子进程；不会调用模型、读取原生账号／会话、操作真实项目或发送网络请求。

脱敏结果：[adopter-workflows.json](../benchmarks/adopter-workflows.json)。只输出允许的布尔项、版本、字节数与退出码，没有硬件／主机／profile 标识、私有路径、项目名或原始输出。

| 检查 | 本轮结果 |
|---|---|
| 初始化、注册、身份与按 assignee 取卡 | 通过 |
| brief 符号检索与 1024-byte 上限 | 通过；该合成命中返回 32 bytes |
| 完整规则导出、镜像对比、规则／正文组装 | 通过 |
| 收件箱发送、读取、ack、归档与重复抑制 | 通过；只归档已确认消息 |
| 两个 Python worker 的 supervisor 运行与正常报告 | 通过 |
| 失败子进程 | 原退出码 3 被保存；dispatch CLI 非零（2） |
| 单次 merged 元数据与 commit 绑定检查 | 通过；不执行真实 Git 合入 |
| shared handoff、lesson、第二主控只读 | 通过 |
| 分域 profile、批准记忆与 `controller start` | 通过；固定样例返回 1,443 JSON bytes，预算 4,096 bytes |
| 逐条事件翻页、多事件 wait、无变化读取 | 通过；该 fixture 无变化响应 216 bytes |
| worker 提前改为待评审后的报告 | 自动挂卡并由 report 读取；不接受手工挂载替代此检查 |

14 个正向检查通过，另验证提前改卡后的自动报告交付。字节数只描述该固定样例，不是生产项目吞吐、模型 token 降幅或费用节省。

## 核心能力与证据范围

| 能力 | 当前依据 | 未证明／边界 |
|---|---|---|
| 卡片状态、branch/commit/verification、body-only 更新 | CLI 实测 + 自动回归 | 元数据不替代实际测试 |
| Todo from-cards、开放状态筛选 | 自动回归 + 合成路径 | 不要求卡片用户再维护独立队列 |
| dispatched worker 与报告 | 正常路径实测、提前改卡／重放回归；有匿名采用反馈 | 迟到 attempt 与重新指派仍受保护 |
| timeout、idle timeout、effort、原线程 resume | 适配器／supervisor 回归 | 本轮不调用原生模型验证每个 provider 的参数 |
| 暂时错误、策略拒绝、fallback／延期 | 分类、预留与迟到结果回归 | 不因拒绝自动换渠道；不是账号额度预测器 |
| changes、分页、OR wait | CLI 实测 + 并发／预算回归 | 无法唤醒所有宿主；超时不是 worker 失败 |
| 规则、受众、附件与完整导出 | CLI 实测 + 版本／附件回归 | 指针／hash 不证明 worker 实际读过 |
| reference 与 lesson | 记录、TSV 往返／冲突、更正回归；lesson CLI 实测 | 显式文件交换；提醒不等于采用 |
| 主控 profile／记忆与原生笔记 | 分域、锁字段、候选、撤销、origin/symlink/权限门及有界 start 回归 | 原生写回和真实全量 memory 类型未实测；同 OS 用户需 sandbox |
| inbox 归档、额度暂停、预留诊断 | 合成端到端与确定性回归 | 只消费已观察错误，不轮询 provider 额度 |
| worker queue、handoff 优先级、assigned／running、batch、integration_base | 单实例／去重／容量门／host pause／transient backoff、低预算交接、状态投影、JSON batch 与 prompt 回归 | 不提供跨机器强锁、强制进程隔离或自动唤醒 |
| inbox 无 ID 发送、批量确认与 MCP 结构化错误 | CLI／MCP 生成 ID、显式 ID 幂等、ack 返回值、before／all 批量确认、archive 与 schema／argparse 条件字段回归 | ack 不等于宿主唤醒；archive 不删除；单批最多 1000 条 |
| 主机重启 reservation、本地依赖、统一列表、cooldown 原因 | boot/host stale 判定、容量忽略 stale、reconcile、dependency gating、paged envelope、非代码 decision、健康原因和大历史追加回归 | 容量仅按项目+host+profile+client-family；MCP 生命周期仍由宿主管理 |
| 代码索引、brief、依赖与提示词路标 | 合成符号命中 + 语言／路标回归 | 本轮样例为 Python；非完整编译器调用图 |
| 批次、决定、metrics、一步关卡 | schema／来源／fence 回归；有使用反馈 | 记录声明，不自动执行 Git 或批准例外 |
| controller lease、容量与未知操作确认 | CLI 第二主控实测 + 并发回归 | 仅协调经过工具的合作客户端 |
| 共享交接、权威集成 ref、session/batch 绑定 | CLI handoff + 回归 | 绑定不追溯分摊全部历史；新 MCP 连接不是永久身份 |
| Codex／Claude 压缩保存与恢复 | 受控回调／去重回归；历史原生手动压缩记录 | 本轮未重新运行自然压缩、自动阈值或长上下文模型实验 |
| Claude 原生子代理观察 | 官方 schema + 受控回调回归 | 自然发生的完整原生子代理生命周期仍未实证；不推断退出码／成功 |
| CLI／hook／MCP SSH bridge | 既有握手验证、隔离与映射协议回归 | 本轮未重新实测双机；映射须显式选择 bridge_config |
| token/cache／hook 开销／任务增量 | 原地导入与计数回归 | 本轮不采集真实账号；无统一费用／因果节省结论 |
| 漂移与未了结承诺 | 当前解析与规则回归；匿名反馈 | 不是对所有文档与外部世界的真实性证明 |

Alpha25 的[公开发行 CI](https://github.com/skyhua0224/continuity-plane/actions/runs/38845950775)通过 268 项测试。文档新增脚本和链接／命令检查另随当前主分支 CI 运行；不改写已发布 wheel 或历史 test count。

## Alpha51 验证

- 回归：`test_board_link` 检查模型实际读到的精简文本以看板链接结尾；完整源码套件 3,660 项。

## Alpha50 验证

- 回归：`test_commit_identity` 新增拉取的协作者提交原样保留、cherry-pick 保留作者、由项目身份提交的他人成果不动；完整源码套件 3,659 项。

## Alpha49 验证

- 回归：`test_web_board`、`test_job_timeline`、`test_board_link`、`test_stall_monitor`、`test_commit_identity`、`test_model_families`、`test_worker_environment`、`test_worker_board`、`test_job_trace`、`test_rule_usage`、`test_diff_hygiene`、`test_style_anchors`、`test_rule_packs`；完整源码套件 3,656 项。
- 校准：作业用量与逐行对照在 3,504 个真实作业上完全一致；diff lint 在 38 个提交上的准确率约 85% 以上；规则使用在约 2,000 个作业上只读统计。
- 提交身份：在真实分支上把外来身份的提交按原文件树重建为项目身份；Codex worker 的 MCP 服务在真实作业上取回了完整的作业变量。

## Alpha48 验证

- 回归：`tests/test_dispatch_worktree_guard.py`（自动建工作区、配方、一步派发）、`test_worker_amend.py`、`test_provider_errors_autoresume.py`、`test_background_work.py`、`test_card_defaults_project_scope.py`、`test_native_cards.py`、`test_controller_start_freshness.py`、`test_quota_model_status.py`、`test_dispatch_perf.py`（限制账本解析、索引加载和子进程次数）、`test_wrapper_workspace.py`；完整源码套件 3,500 项。
- 派发性能：同一份 3,000 张卡的生成安装上，预览 CPU 3.88 → 0.93 秒，正式派发 3.94 → 1.37 秒，MCP 预览 3.36 → 1.09 秒（三次取中位数）。
- 线路报错：一次真实失败作业的输出被归为 `provider-config`，摘要为 `Provider error 400: … requires Responses for tool calls; this account only supports Chat Completions`。

## Alpha47 验证

- 回归：`tests/test_diagnostics.py`（三种格式、按改动选择、三种门禁模式、MCP 交付同样被拦截、未匹配的失败仍算失败、派发方记录）与 `tests/test_rules_governance.py`（元数据、enforced 规则不注入、领域选择、超预算照常投递、主控起始包只带指针、lint 只读取可能含规则副本的文件）；完整源码套件 3,410 项。
- 规则 lint 在一个 50 条规则的真实项目上用时 0.2 秒。

## Alpha46 验证

- 回归：`tests/test_controller_wake.py` 新增两个项目互不覆盖、重装重启并报告替换、旧服务迁移、测试经运行中的中继投递、不同项目共用数据目录；完整源码套件 3,392 项。

## Alpha45 验证

- 回归：`tests/test_owner_topics_follow.py`、`test_card_command_errors.py`，`test_controller_wake.py` 新增历史不补发两项，`test_agy_integration.py` 新增工具名长度检查；agy 1.5.25 严格校验通过。

## Alpha44 验证

- 回归：`tests/test_board.py`、`test_task_lifecycle.py`、`test_goals.py`、`test_mcp_live_upgrade.py`、`test_agent_text_enforcement.py`；完整源码套件 3,376 项。
- 看板：3,003 张卡的合成账本 0.44 秒就绪；只读加载真实的 2,854 张卡账本 0.16 秒。
- 原地升级：从包副本启动两个 MCP 服务，改动代码后同一进程号继续应答，缓冲中的第二个请求也被回答，并发出工具列表变化通知。

## Alpha43 验证

- 回归：`tests/test_verification_gate.py`、`test_check_changes.py`、`test_dispatcher_verify.py`、`test_review_commit_binding.py`、`test_worker_stop.py`、`test_wrapper_workspace.py`、`test_runner_launch.py`、`test_owner_media.py`；完整源码套件 3,350 项。
- 真实 GLM worker 端到端：受保护检查改动被记录，派发方验证绑定 worker 提交，审查绑定提交并附清单，enforce 下接受改动与审查后完成。
- 七处基准延迟门禁在 8 路并行、负载约 15–23 时通过。

## Alpha42 验证

- 回归：`tests/test_controller_wake.py` 新增 setup 用例（线程来自会话、未知线程拒绝且不登记、经 `--remote` 带租约登记）；`tests/test_worker_events_usability.py` 新增 `--since head`、超前游标拒绝与消费者游标重置；完整源码套件 3,252 项。
- 真实 T3 会话：`wake-relay setup` 读出本会话线程、确认存在、经 SSH 在另一台主机登记，测试消息经 `t3 thread send` 送达该会话。早退出（启动即认证失败）的任务在 Alpha41 上已记录运行环境。

## Alpha41 验证

- 回归：新增 `tests/test_controller_wake.py`、`test_worker_events_usability.py`、`test_dispatch_worktree_guard.py`、`test_dispatch_empty_round_guard.py`、`test_quota_per_account.py`、`test_channel_capacity.py`、`test_worker_runtime_env.py`、`test_commit_fetch_back.py`；完整源码套件 3,245 项，发版前唯一的失败是一条文档示例用了不存在的卡片，改正后重跑通过。
- 跨机器唤醒：状态与 worker 在一台主机、relay 在另一台经 SSH，30 秒空任务结束后 1.28 秒投递；目标不可达时记 3 次 `wake-failed`，恢复后第 4 次送达。投递到真实 T3 线程只用替身验证。
- 持久游标：在真实数据根上，新消费者从当前开始、历史分段读完、无变化等 5 秒用 0.1 秒 CPU。运行环境：在被 ananicy 设为 SCHED_IDLE 的真实环境里，声明 `normal-sched` 的卡得到警告。渠道推导：现有全部执行器归入的渠道与外部渠道闸门一致。
- 审查中修正：持久游标首次读取在有历史的项目上会因超出输出上限失败；运行环境每 5 秒启动一个探测进程且样本无上限；relay 会执行状态主机上登记的可执行路径；空转判断把被额度中断的尝试算作一轮；采用者示例在新的工作树门禁下会被拒绝。均已修正并加测试。

## Alpha40 验证

- 回归：`tests/test_agy_executor.py`、`tests/test_agy_integration.py` 共 25 项，通知通道 131 项；完整源码套件 3,083 项。
- agy 1.5.13（Linux）真机：用 Continuity 派发并续接一张卡，worker 在卡片工作树里写文件、通过 MCP 交回报告；工作区级和全局安装插件后，会话开始的恢复提示、新一轮的规划提示、工具调用后排队的提醒、每轮结束保存交接和 `--conversation` 续接后的恢复都在真实会话里出现；`agy plugin validate --strict` 通过。
- 额度：四个执行器的 `quota refresh` 与 `/usage` 一致；`/usage` 连读 6 次中有 1 次返回较旧的数据，所以连读三次取最紧的一次。真实的额度耗尽和限流报错原文没有收集到。
- 未验证：macOS 和 Windows 上的 agy、跨主机 hook 转发（只有自动测试）。Codex 和 Claude 的 hooks 改为共用同一段处理代码，原有回归全部通过，Claude 会话经 SSH 桥接实测正常。

## Alpha39 验证

- 回归：`tests/test_a39_owner_presentation.py`、`tests/test_storage_lifecycle.py`；通知通道相关 128 项、存储清理 25 项。完整源码套件 3,054 项，发版前唯一的失败是本版需要刷新的采用者回执与文档生命周期回执，刷新后重跑通过。
- 原生 Windows 11（Python 3.12）：通知通道与存储清理相关 157 项通过（3 项按平台跳过）。这一轮在 Windows 上发现并修复了文件 URI 盘符解析、缺少 `os.statvfs`，以及用户目录本身是 Git 仓库时临时目录无法清理的问题。
- 线上 Bot API：按钮颜色、失效按钮、`tg-time`、可折叠引用、表情回执、置顶、富文本消息（含表格、可展开段落、列表）、小组件和小组件数据更新都先单独调用确认。所有者在 Telegram 上实际使用了回执 👀→👌、`/panel` 小组件和富文本报告。中风险审批的临时确认、话题模式只有自动测试；话题模式需要在 @BotFather 开启。
- 存储清理：在临时目录里按文档示例完整走通登记、报告（含未登记目录）、预览和 `--apply`；对真实项目只运行过只读的 `report` 与预览 `gc`。采用者工作流回执用 Alpha39 公开 wheel 在新虚拟环境中重新生成，14 个工作流结果与 Alpha38 相同。

## Alpha38 验证

- 回归：`tests/test_a38_*.py`、`tests/test_windows_portability.py`；完整源码套件 2,970 项，失败的文件与 Alpha37 的 main 相同（M2 状态存储、M6、M7-05、M8-02、M9-07 基准与公开构建相关文件），延迟门在机器空闲时单独重跑通过。
- 原生 Windows 11（Python 3.12，无 WSL）：152 项相关测试通过（3 项按平台跳过）；8 个进程并发写 80 张卡片无丢失；登录启动项、后台运行、单实例锁、日志文件和 webhook 投递实测通过；从 Windows 直接发出 Telegram 消息；hook 入口处理 SessionStart、UserPromptSubmit、PostToolUse、StopFailure、Stop、SessionEnd 均正常，`StopFailure` 记为 `session.stop-failed`。Windows 上的 Claude Code 会话未实机验证。
- Telegram 实测：状态与列表视图、按钮、待办卡、阶段总结、提问与回答、审批和叫醒。只批准部分项目、自由文本回答只有自动测试。
- Webhook：Apprise 2.2.0 通过 CLI 发到本地 JSON 接收端；飞书、钉钉地址转换由测试覆盖，没有在真实群里验证。macOS launchd 未实机验证。

## Alpha37 验证

- 回归：`tests/test_a37_*.py`；完整源码套件 2,897 项，仅 M7-05 收据与 M8-10 延迟门失败，与 Alpha35 相同。`self-update` 只做过预演。更新检测已对真实 PyPI 验证：后台查询、终端提示、管道不输出、标准输出不变、关闭开关。

## Alpha36 验证

- 真实 Agent 会话：Claude Code（Sonnet 5.5）在隔离数据目录中运行主控、接手、代码查找三个场景，每个场景每个版本 3 次，用户提示不提 Continuity；用 `tools/run_agent_adoption_eval.py` 统计 MCP／CLI 调用、token 与成本。Codex 执行者场景因评测期间额度用尽未完成。
- 大项目读取、代码定位、压缩后接续、等待执行者、MCP 代理重连：方法与数字见[版本说明](release-alpha36.md#-实测--measurements)。
- 回归：`tests/test_agent_tools.py`、`test_agent_steering.py`、`test_adoption_telemetry.py` 及 `tests/test_a36_*.py`；完整源码套件 2,764 项，仅 M7-05 收据与 M8-10 延迟门失败，与 Alpha35 相同。

## Alpha35 采用问题回归

| 修复 | 本轮证据 | 保留边界 |
|---|---|---|
| worker 事件漏接与轮询窗口 | `worker events --follow` 在进程启动后追加事件、从 cursor 输出 NDJSON；多项目 cursor 解析回归 | 本地 CLI 流不是远程唤醒服务；`--all-projects` 使用 project:cursor 对 |
| inbox 完成通知 | `inbox wait` 从持久 change 读取新消息，`inbox unread --count` 与同一未确认事实一致 | ack 仍是接收方动作；不保证另一台宿主的 AI 被唤醒 |
| job 终态与现场 | `job.json`／索引 running→completed、exit_code=0、实际 cwd／HEAD、结束 cursor 和 metadata 失败非阻塞回归 | 旧 job 缺失字段不补造；没有 heartbeat 的 native child 仍是观察 |
| 派发热路径与输出 | 无 running binding 时禁止历史扫描；有 binding 从启动 cursor 增量读；heartbeat 标记 build-lock idle；task show 默认 64 KiB | 超长单记录仍有明确预算失败；不会杀等待锁的进程 |
| 容量、quota 与 fallback | 跨注册项目 host gate、旧 boot 排除、expired cooldown 放行；项目 fallback 仅 transient 后换 sonnet 并改派 | host capacity 是 operator 声明；认证／内容策略拒绝不 fallback；不是账号额度查询 |
| 卡片语义与安全 | queued 保留 assignee、显式 unassign、controller lease 改派原因、superseded 依赖；PATH Git guard；异步 completion hook | Git wrapper 不是安全沙箱；绝对路径可绕过；hook 不是远程唤醒 |

聚焦 Alpha35 回归位于 `tests/test_alpha35_control_observability.py`；原有 supervisor、dispatch、project-context、controller-recovery 与 adoption 回归同时运行。

## Alpha34 采用问题回归

| 修复 | 本轮证据 | 保留边界 |
|---|---|---|
| HTTP 拦截与内容拒绝 | 401/403、Cloudflare、cf-ray、代理页与明确 `cyber_policy` 的优先序回归；旧 job 自动分类更正 | 明确模型安全标记仍阻断自动重放；复核解除需要理由与精确 job |
| 自动与人工续跑 | 403 场景同一 thread 的 dry-run resume；exact-job 解除、幂等事件和结果更正 | `operator-cleared` 是本地审计决定，不是 provider 鉴权或新的内容安全批准 |

## Alpha33 采用问题回归

| 修复 | 本轮证据 | 保留边界 |
|---|---|---|
| 派发热路径 | 增量 safety index、损坏重建、只消费追加尾部、真实大项目首次/后续耗时 | 首次升级仍需一次顺序回填；change log 仍是权威 |
| 输入与输出预算 | 空 body 在策略历史前失败；`batch-list` 超大预算封顶并返回 cursor | 单条记录无法放入 131072 字节时仍明确报错，不静默丢记录 |
| token 诊断 | 过期、owner、缺 token、错项目 token 分别说明 | controller token 是协作 fence，不是原生账号认证 |

## Alpha32 采用问题回归

| 修复 | 本轮证据 | 保留边界 |
|---|---|---|
| 重启遗留 reservation | host/boot 指纹、旧 reservation 的 boot 时间判断、reservation inventory、dry-run/apply reconcile、clear 结果和容量忽略 stale 回归 | 只清理能证明 stale 的记录；unknown/live 保留 |
| 依赖与列表 | 本地 Gitea 同构 dependencies、dependencies-ready、claim/active/dispatch 门和统一 paged envelope | 依赖是排序提示和运行门，不构成模块所有权 |
| 决定、健康与性能 | 非代码 decision 无 commit、dispatch-health 原因/task/attempt、无 event-id 不扫完整历史 | 当前项目锁定仍可能等待其他 writer；不是无限并发性能保证 |
| MCP 主机重启 | collaboration doctor 明确宿主管理与 CLI／SSH 降级路径 | Continuity 不自动拉起宿主 stdio 进程 |

## Alpha31 采用问题回归

| 修复 | 本轮证据 | 保留边界 |
|---|---|---|
| MCP send 缺 message_id | CLI／MCP 缺省生成并返回 ID；显式 ID 重发不重复投递；返回 ID 可 ack | 自动 ID 不提供重试幂等；需要重发幂等时显式传 ID |
| MCP 裸异常 | inbox 缺 sender 与 planning 非法参数均返回 isError／structuredContent／failed_gate | JSON-RPC 协议错误仍用于未知工具或非法 envelope |
| 大批未确认 inbox | 时间窗或 all 的受限批量 ack，随后 archive 已确认消息 | 使用者仍需决定确认范围；不自动确认历史消息 |
| root／project 漂移 | 错误显示请求 root／project 与两边注册身份及纠正命令 | 本地注册不会与远端权威状态自动合并 |

## Alpha30 采用问题回归

| 修复 | 本轮证据 | 保留边界 |
|---|---|---|
| 持久派发队列 | 单实例锁、优先级、重复抑制、host pause、容量门、quota／rate-limit 退避和状态回归 | 锁覆盖同一项目／数据根；不是远端队列或 provider SLA |
| handoff 截断 | 1 KiB 预算下仍保留 pending decision、blocked 与 failed attempt | 普通 change 历史可省略；完整细节需提高预算 |
| Todo 状态 | assigned 与实际 running binding 分开，blocked 带原因 | 无 heartbeat 的 native child 仍是观察，不是受控运行证明 |
| usage limit | quota 优先于泛化 policy 文案；自动 quota 记录、暂停与旧 job 分类更正回归 | 只使用 provider 错误中的 reset；未知 reset 不伪造 |
| shell-safe batch | 文件与 stdin JSON、首错停止、本地／共享字段路径回归 | 不是跨 Issue 全有或全无事务 |
| reservation 与 integration base | live／stale／unknown 诊断；worker prompt 带非授权 base | 诊断不自动终止或接管进程；base 不授权合入 |

## Alpha29 采用问题回归

| 修复 | 本轮证据 | 保留边界 |
|---|---|---|
| 提前改卡仍挂报告 | 待评审／完成／merged／blocked、迟到与重放回归；CLI 自动读取 | 旧 attempt、换执行者不覆盖新附件 |
| 稳定执行者 | 两个全新 MCP 进程；不同连接 ID 的卡片 Todo 激活 | 明确配置 executor_id/CONTINUITY_ASSIGNEE；不自动接管旧身份 |
| 可执行提示 | 命令经真实 parser 校验、去重、卡片不建第二队列 | 未知写参数不自动推断；不证明 worker 已采纳 |
| 来源 TSV | Unicode、扩展列、幂等、冲突／无效行无部分写入、MCP 接口 | 显式导入导出；不覆盖已有文件、不自动同步或验证已读 |
| 映射远端检索 | 独立合成仓库经 CLI 接收协议检索；映射失败／超预算拒绝 | 未做真实双机新实测；无任意远端文件／进程管理 |

回归入口：[test_a26_adoption.py](../tests/test_a26_adoption.py)，13 项 Alpha26 合成检查。Alpha35 可观察性用例位于 `tests/test_alpha35_control_observability.py`；Alpha34 分类与复核解除用例保留在 `tests/test_alpha34_policy_classification.py`。[版本说明](release-alpha35.md)列出本版边界。

## 隐私与效果声明

公开证据只输出允许的聚合；原始会话、凭据、设备标识、私有项目与 profile 目录不进入 Git。宿主 usage 在所属机器／profile 原地读取，不能搬到别处查询。

高提示词缓存命中不等于 Continuity 导致的省 token。净字节为负也必须保留。长期每任务成本、窗口利用率和压缩间工作量需要可比较的真实会话、同源计数与明确质量门；当前未知项不填数字。
