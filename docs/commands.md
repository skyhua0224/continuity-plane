# 命令与工具参考

[English](commands.en.md) · [项目首页](../README.md) · [文档导航](README.md)

本页按功能列出 Continuity 命令、MCP 工具和 hooks，供你查询参数与适用范围。首次使用请先阅读[项目首页](../README.md)和[使用说明](../USAGE.md)。命令的完整参数以 `continuity help <操作>` 为准。

<a id="start"></a>
## 安装后先跑通一件事

需要 Python 3.11+；代码索引还需要 Git。推荐用 pipx 安装，让宿主插件也能找到 CLI：

```bash
pipx install 'continuity-plane==0.1.0a56'
continuity --version
# 在目标仓库登记项目；demo 换成稳定的项目 ID
continuity collaboration register --project-id demo --control-root . --repository-root .
continuity whoami --root . --assignee controller --controller controller
```

已有安装、venv、Windows 路径及 pipx/uv 升级见[部署说明](deployment.md)。宿主进程的 PATH 必须能找到 CLI；使用 venv 时可在 MCP 配置中填写可执行文件的绝对路径。

`continuity self-update [--dry-run] [--force]` 使用本安装所用的工具（pipx、uv 或虚拟环境）升级。升级成功或已是最新时退出码为 0；查询或升级失败时为 1；遇到 editable、源码、系统解释器或私有安装时拒绝并退出 2；本机有执行者作业运行而推迟时为 3（`--force` 可覆盖）。`continuity doctor` 的 `versions` 字段给出 CLI、MCP 启动器、插件版本与不一致项。详见[更新提示](deployment.md#更新提示与-continuity-self-update)。

登记项目后即可使用下方 Todo 和协作功能。需要项目内 `.continuity/`、治理模板与权威 State 时，再运行 `continuity init --root . --project-id demo`；已有目录无需重复初始化。`whoami` 显示本次身份，但不会自动授予主控租约。每个并发执行方（会话）应使用独立且稳定的名称，不应将临时 MCP connection ID 用作 assignee。

<a id="todo"></a>
## Todo

**个人清单**：把明确的多事项指令编译成持久队列，查看当前项，记录结果后继续下一项。

```bash
# 一个人维护自己的执行清单
continuity todo compile --project-id demo --session-id controller --prompt '修复解析边界；补充回归测试；整理验证结果'
continuity todo list --project-id demo --format brief
continuity todo complete --project-id demo --item-id ITEM_ID --result '已完成该项并保留验证结果'
```

从 list 输出复制 `ITEM_ID`。使用 `activate --item-id … --reason …` 显式切换事项，使用 `block --item-id … --reason …` 记录阻塞，使用 `link` 将事项关联到现有任务卡。complete 可按 ID 完成任意未关闭事项，完成顺序不必与初始顺序一致。

**已有任务卡**：从任务卡生成 Todo 视图，避免维护重复计划。

```bash
continuity todo from-cards --project-id demo --assignee worker-a
continuity todo list --project-id demo --format brief
```

视图随任务卡状态变化，默认仅显示未关闭状态；使用重复的 `--status` 或 `--all` 可调整筛选条件。brief 格式中的 `execution_state` 区分 queued、assigned、running、blocked 和 review：已分配给执行者但尚未派发的任务卡显示 assigned；仅存在运行中 execution binding 时显示 running。阻塞项同时显示简短原因。旧队列作为历史保留。任务卡视图的 activate 使用 `--assignee` 或 `CONTINUITY_ASSIGNEE`，`session-id` 仅用作接续标签。参数详见 `continuity help todo.compile` 和 `continuity help todo.from-cards`。

<a id="collaboration"></a>
## collaboration

### 创建、分配与更新任务卡

每张任务卡记录任务正文、目标、下一步、验收条件、负责人、泳道和优先级；还可记录 worktree、允许文件、分支、提交、验证和最终报告。以下示例在同一 demo 项目创建任务卡：

```bash
# 主控创建并分给独立的执行者实例
continuity collaboration task add --project-id demo --task-id parser-fix --lane-id parser --mode patch --priority p1 \
  --title '修复解析边界' --objective '只修改解析器及其回归测试' \
  --next-action '定位相关符号并复现边界输入' --exit-criterion '回归可复现且报告列出未验证项' \
  --assignee worker-a --allowed-file src/parser.py --allowed-file tests/ \
  --body '核对现有解析约束，补回归后修复；保留命令、结果和范围外发现。'
continuity collaboration task list --project-id demo --assignee worker-a --status queued --format brief
continuity collaboration packet --project-id demo --assignee worker-a
```

packet 返回已派发给你的主任务卡和有界协作入口；使用 task show 查看完整正文。提示词由规则和任务卡内容组装。手动执行时，可认领并更新任务卡：

```bash
continuity collaboration task claim --project-id demo --task-id parser-fix --assignee worker-a
continuity collaboration task update --project-id demo --task-id parser-fix --body '补充已确认的任务范围与测试入口'
continuity collaboration task show --project-id demo --task-id parser-fix --include-report --format brief
```

仅更新正文时无需重复指定 status。将状态改为 queued 会保留 assignee；只有显式指定 `--unassign` 才会清除 assignee。当前主控租约持有者可记录 `--reason` 后改派任务卡，无需使用其他身份。常见状态包括 queued、dispatched、active、blocked、ready-for-review、completed、merged、rejected 和 superseded；本地完成与最终评审分开。列表支持按状态、assignee、lane、关键词、更新时间和结果数筛选；使用 `--all` 包含已关闭任务卡，使用 `--full` 展开字段。`task show` 的默认预算为 64 KiB；较大的列表可使用返回的 `next_cursor` 分页。优先级为 p0、p1、p2；泳道用于区分并行工作。allowed-file 是范围声明，不是操作系统沙箱。

### 项目目标 / Project goal

每个项目可以保存一个总目标和有序里程碑。目标写入由 `owner` 身份或当前主控租约持有者执行；进度根据任务卡状态计算，关闭的任务卡不计入分母：

```bash
continuity goal set --project-id demo --actor owner --title '交付稳定的解析器' --success-criterion '回归测试通过'
continuity goal milestone add --project-id demo --actor owner --milestone-id parser --title '解析器' --status active
continuity collaboration task update --project-id demo --task-id parser-fix --milestone parser
continuity goal progress --project-id demo --format brief
continuity goal show --project-id demo --format json
```

`goal import-master --file MASTER.md --dry-run` 先预览第一条 H1 和目标章节下的里程碑；确认后加 `--apply --project-id demo --actor owner` 写入结构化目标。所有写入支持 `--expected-revision`，冲突会被拒绝。

自 Alpha35 起提供[私有 Gitea Issue／PR 后端](gitea-collaboration.md)：成员使用各自本机的 CLI／MCP 和 tea 登录，共享任务、认领、接受交接及真实 PR 评审请求，无需 Continuity 服务器。Issue 是任务权威记录，本地仅保留缓存；冲突会明确报告，认领不提供跨机器强锁。[仓库与全局配置规范](collaboration-storage.md)说明哪些文件可以提交，哪些必须保留在本机。本节本地任务卡示例与 Gitea 模式相互独立。

### 关闭、重开、归档与批量处理

关闭任务卡会记录原因、操作者、时间和此前状态：`close --kind stale|duplicate|obsolete` 将状态设为 superseded，`--kind wont-do` 将状态设为 rejected。关闭运行中的任务卡前，须先运行 `continuity worker stop`。`reopen` 将 superseded 或 rejected 任务卡设回 queued，并保留关闭历史。`archive` 默认仅预览；指定 `--apply` 后，completed、merged、superseded、rejected 任务卡及其详情会追加到按月 JSONL，并保留可按 ID 查询的归档索引。`task show` 和 `task list --archived` 可读取归档任务卡。

```bash
continuity task close --project-id demo --task-id old-card --kind stale --reason '已过期' --actor owner
continuity task reopen --project-id demo --task-id old-card --reason '需求恢复' --actor owner
continuity task archive --project-id demo --ended-before 30d --apply --actor owner
continuity task bulk-close --project-id demo --status queued --query 'parser' --kind obsolete --reason '范围已取消' --apply --actor owner
continuity task list --project-id demo --archived --query parser
```

批量关闭和归档操作都会先输出预览；应用操作时会写入批次 ID。归档任务卡的 completed、merged、superseded 状态仍可满足依赖。

在 SSH、zsh 或其他容易发生引号拆分的环境，批量更新可把正文和字段放进 JSON 文件：

```bash
continuity collaboration task update --project-id demo --batch updates.json
cat updates.json | continuity collaboration task update --project-id demo --batch -
```

批次按文件顺序执行，最多 50 项；遇到第一项错误就停止并返回完成／失败索引，不宣称全有或全无事务。共享 Gitea 模式仍要求每项携带 `operation_id` 与 `expected_remote_revision`。

`--dependency ID`（可重复）在本地和 Gitea 卡上表达前置任务；completed、merged 与 superseded 都视为终态。`task list --dependencies-ready` 只返回满足这一条件的卡。未满足依赖会阻止 claim、转 active 和 dispatch。旧卡正文里的“Depends on:” 不会被静默猜测成依赖；list 会给出迁移提示。两种后端的 `task list` 都返回同一 envelope：`items`、`total_items`、`next_cursor`、`has_more`，不再混用 list 和 object。

`task list --format json` 的每一行都包含 `priority`、`milestone_id`、`created_at` 和 `updated_at`；MCP 工具 `continuity_task_list` 返回相同字段。`task update --clear-commit`（MCP 使用 `clear_commit` 或 `commit: ""`）会清除过期的提交字段并记录 `task.commit-cleared` 事件。`commit` 为空后，任务卡可重新派发。`--mode review` 的任务卡，或所有已记录作业的 `usage.files_changed` 均为 0 的任务卡，可在不指定 `--fresh` 的情况下开始新一轮；仍有实际改动的任务卡继续遵循原有保护要求，使用 `--fresh`、`worker resume` 或 `worker handoff`。

`task add` 必须提供非空的 `--body` 或 `--body-file`；没有正文的任务卡不能派发。本地后端的 `task update --body`（以及 `--title`、`--objective`、`--priority`、`--exit-criterion`）可用于修订任务卡。正文每次变化都会生成修订号和 sha256，并写入 change log；dispatch 会将正文 sha256 和修订号记录到作业。任务卡可在依赖完成前声明依赖：`task add --assignee X --dependency Y` 创建的任务卡状态为 `queued`；Y 完成、合入或被取代前，claim、转为 active 和 dispatch 均会被拒绝。`--mode review` 是合法模式；模式、优先级或状态无效时，错误会列出合法值。长度超限错误会说明字段、实际字节数和上限（`next_action` 最多 4096 字节）。`task update --dry-run` 仅校验并打印更新后的任务卡（`dry_run: true`），不会写入；共享 Gitea 任务不支持此选项。改派时若缺少 `--actor`，命令会返回包含 `missing_argument: "--actor"` 的 JSON，任务卡保持不变。MCP 工具 `continuity_task_add` 的 `exit_criterion` 可为单个字符串或列表，也可用 `body_file`（状态主机上的路径）替代 `body`。

按任务卡限制模型：`task add／update --min-tier strong|standard|light --deny-model 名称`（可重复；`task update --clear-model-constraints` 清除）。dispatch、队列、handoff 与 fallback 会拒绝低于该档或在拒绝列表中的模型，并列出允许的模型。operator 使用 `worker configure --model 名称 ... --tier strong` 为适配器指定档位；未指定档位时采用内置模型族默认值（opus、sol、grok 为 strong；sonnet、astra、glm 为 standard；luna、haiku 为 light；其余为 standard）。任务卡禁止的 fallback 候选会被跳过。

任务卡可以声明执行者的运行环境需求：`task add／update --requires normal-sched --requires netns`（可重复，整体替换；`--requires-policy warn|reject` 设定不满足需求时的处理方式，缺省继承项目策略；`task update --clear-requires` 清除）。可选需求名包括：`normal-sched`（调度类不是 SCHED_IDLE）、`netns`（能够创建网络命名空间，`unshare -rn true` 成功）、`cap-net-admin`（有效能力包含 CAP_NET_ADMIN）；未知名称会报错并列出全部选项。dispatch、resume、handoff 和队列启动会在执行者启动前采样派发进程本身（执行者继承该进程的调度类、nice、凭据和 cgroup）。需求全部满足时正常启动；存在不满足项时，默认发出明确警告：stderr 多行说明未满足项、观测结果、可能原因（例如 ananicy 按进程名降级、派发会话本身已处于 idle、非特权 user namespace 被禁用）和修正办法（调整 ananicy 规则并通过 `systemd-run --user` 从干净单元重新启动、使用需要 CAP_SYS_NICE 的 `chrt`／`renice`，或改在具有相应权限的主机执行）。同时写入 change feed 事件 `dispatch.runtime-env-warning`，作业记录 `runtime_requirements` 与 `launch_runtime_env`。任务卡设置 `--requires-policy reject` 或项目设置 `context-set --worker-requirements-policy reject` 时，启动会被拒绝：结构化错误 `failed_gate=runtime_requirements` 会提供相同说明及三种处理方式（放宽任务卡策略、放宽项目策略，或本次派发指定 `--ignore-runtime-requirements`），并写入事件 `dispatch.runtime-env-refused`。`--dry-run` 会报告相同拒绝，但不写入事件。强制使用 `--ignore-runtime-requirements` 启动时记录 `action=ignored`，并写入事件 `dispatch.runtime-env-override`。无法采样的字段（非 Linux 平台、进程已退出）记录为 unknown，仅作提示，不会导致拒绝；需求对应字段为 unknown 时同样仅作提示。项目默认策略为 `warn`，`context-show` 显示 `worker_requirements_guard`。

子控信号隔离默认关闭。`task add／update --worker-kill-guard on|off|inherit` 设定单卡，`context-set --worker-kill-guard on|off|inherit` 设定项目（任务卡优先），都未设定时看派发者环境变量 `CONTINUITY_WORKER_KILL_GUARD=on`。开启后 Linux 子控只能给自己启动的进程发信号，`sudo` 等提权助手失效。

可选地为项目内每个后台 worker 作业启用独立 systemd user scope 内存上限：`continuity collaboration context-set --project-id demo --integration-root /srv/repo --worker-memory-max 4G --worker-memory-swap-max 8G`，并可用 `--worker-memory-high 3G` 设置软上限；`context-set` 的返回和 `continuity collaboration context-show` 的 `worker_memory_scope` 字段会显示当前限值（未设置时 `enabled` 为 `false`）。限值接受字节数、大写 `K/M/G/T` 单位或 `infinity`；`0` 只允许用于 `MemorySwapMax`。不设置时关闭此功能。Linux 上 `systemd-run` 与 user manager 可用时，runner 位于独立 scope，job 记录配置限额、scope unit 和启动方式；若不可用（包括 macOS、Windows 或没有 user manager 的容器/SSH 环境），保持原启动方式，并在 job 记录 fallback 原因，不拒绝派发。scope 内任一进程触发 OOM 时终态错误类别为 `cgroup-oom`，不归为 provider 配置错误。

### 看板（TUI）

在终端中按项目查看和管理目标、里程碑与任务卡：

```bash
pipx inject continuity-plane textual   # 或 pip install 'continuity-plane[tui]'
continuity board                       # 远端状态主机：ssh -t HOST continuity board
```

`continuity board` 需要 stdin、stdout 和 stderr 都连接终端；非交互环境请使用 `continuity web`、`continuity status` 或 `continuity owner panel`。

左侧显示项目，中间显示目标、里程碑进度和任务卡列表，右侧显示选中任务卡的详情（报告标题、验证印记、门禁缺口、审查状态和改动的检查）。操作以 `owner` 身份执行，并经过与 CLI 相同的检查：

| 键 | 作用 | 键 | 作用 |
|---|---|---|---|
| `1` `2` `3` `4` `0` | 未结束 / 待审查 / 排队 / 阻塞 / 全部 | `/` | 搜索编号或标题 |
| `a` | 验收（完成） | `c` | 关闭（选类型、写原因） |
| `o` | 重开 | `p` | 切换优先级 |
| `m` | 挂到里程碑 | `f` | 按里程碑过滤 |
| `x` | 归档已结束的卡 | `B` | 批量关闭：先预览数量，确认后执行 |
| `g` | 设置项目目标 | `M` | 添加里程碑 |
| `r` | 刷新 | `q` | 退出 |

`owner` 是声明的身份，不是认证机制。能够在状态主机上运行命令的用户均可使用该身份操作，其权限与编辑状态文件相同。

### Web 看板（只读）

使用 Python 标准库和随包提供的静态资源，可在浏览器中查看跨项目进度、执行者名册（包括进程存活状态、静默时长和自动接续等待）、任务卡详情（包括安全 Markdown 报告渲染、验证缺口和修订记录）及 change journal 事件流（SSE；断线后自动改用轮询）。此功能无需第三方服务端或外部静态资源：

```bash
continuity web                                                # 默认仅监听 127.0.0.1:8765
continuity web --open                                         # 启动并在默认浏览器打开
continuity web --host 0.0.0.0 --port 8765 --public-url http://10.0.0.2:8765 --allow-cidr 10.0.0.0/24
continuity web pair --project-id <id>                        # 生成一次性配对码，让浏览器可以写入
continuity web service install --host 127.0.0.1 --port 8765   # 安装并重启登录服务（systemd 单元名 continuity-web）
continuity web service status
continuity web service uninstall
```

深链接使用 hash 路由：`<url>/#/projects/<id>` 打开项目总览，`<url>/#/projects/<id>/cards/<task>` 打开任务卡详情。服务启动时原子写入 `<data_root>/web/server.json`（记录 `url`、`pid`、`pid_identity` 与 `started_at`），正常退出时删除；只有进程仍在运行且身份一致时，`web_server_info.current_url(data_root)` 才会返回链接。事件流支持按类型（含 `board.post`）、任务卡和模型筛选。

**作业时间线与用量**：`<url>/#/projects/<id>/jobs/<job>` 打开单个作业的时间线（可从执行者名册中的“Timeline”链接或任务卡的最近作业列表进入）。头部显示结果、总时长、token（总数、输入／输出、缓存命中率）、轮次、工具调用（含失败数）、模型和行为警告。下方的瀑布式时间线按共享刻度展示有记录时间的步骤，包括排队、执行者启动、各次尝试、自动接续等待、后台等待、取回提交、提交身份、调度器验证和主控唤醒。模型轮次和工具调用来自 `output.jsonl`；输出行没有时间戳，因此按顺序列出并标记为“unrecorded”，不推算时间。只有上界的步骤（例如验证）以斜纹条表示并标注“≤”。每个步骤均可展开查看详情；工具调用输出受限，仅列出前后若干条，其余以计数表示。执行者名册中的每个作业还显示用量行（总 token、缓存命中率、轮次、工具调用／失败）和行为警告标记；运行中的作业从输出末尾增量读取，并标记为 live。JSON 接口为 `GET /api/projects/<id>/jobs/<job>/timeline`：`{schema_version, project_id, job_id, task_id, job, origin, span_ms, steps[{sequence, stage, started_at, offset_ms, duration_ms, data}], usage, behaviour, bounds}`。用量字段采用 OpenTelemetry gen_ai 命名（`gen_ai.usage.input_tokens`、`gen_ai.usage.output_tokens`、`gen_ai.usage.cache_read.input_tokens`）；字段按名称筛选，不包含令牌或提示词。

**网页控制台与写入**：控制台位于 `<url>/`，旧版看板位于 `<url>/board/`。浏览功能默认为只读。在 Continuity 主机的终端运行 `continuity web pair --project-id <id>` 可生成配对码；代理或脚本等非终端环境需要提供主控令牌。项目必须有在线主控。配对码有效期为 5 分钟、仅可使用一次，每分钟最多签发 5 个。浏览器配对后会获得有效期为 15 分钟的 `HttpOnly; SameSite=Strict` 会话；使用期间会自动续期，最长为 12 小时。运行 `continuity web pair revoke --project-id <id>` 可立即撤销会话。可写入内容包括补充要求、追问、待办的新增／修改／完成／移除，以及回答或跳过问题。每次写入先由 prepare 返回预览，再由 commit 提交；目标内容、主控租约或会话发生变化时，提交会被拒绝。重复提交会返回首次提交的结果，操作记录保存在 `<data_root>/web/action-audit.jsonl`。追问不会启动或接续作业。

**安全模型**：除上述配对、会话与写入接口外，`GET`/`HEAD` 以外的请求均返回 `405`；写入接口同样校验令牌与网段，并拒绝跨源请求。所有 API 响应按字段白名单构造，绝不透传 `job.json` 中的 `controller_token` 等机密，前端渲染对全部内容转义并限制链接协议。默认只绑定 `127.0.0.1`；绑定非回环地址时必须启用令牌（未传 `--token-file` 时在数据目录下以 `0600` 权限生成 `<data_root>/web/token`），启动时只打印一次含令牌的一次性 `/?token=` 登录链接（验证后写入 `HttpOnly; SameSite=Lax` cookie 并 302 去掉 URL 中的令牌），之后所有请求均校验 `Authorization: Bearer`、`X-Continuity-Token` 或该 cookie。来自回环地址及 `--allow-cidr`（可重复）所列网段的请求免令牌，使分享深链接无需携带机密；网段之外的请求仍必须携带令牌。

**回复末尾的看板链接**：`continuity web` 运行期间（服务地址和进程记录在 `<data_root>/web/server.json`），主控通过 MCP 改变 Continuity 状态的操作（创建、更新或关闭任务卡，实际派发和换模型，以及需要写入的 `continuity_plan` 操作）会在返回结果中附加 `board_link`。该字段提供项目或任务卡的深链接，并提示主控在回复末尾附上链接。只读调用、预览和执行者调用不会附加该字段；看板未运行时也不会附加。链接使用 `--public-url` 指定的地址；配合 `--allow-cidr` 放行常用网段后，链接无需令牌。若对话客户端支持状态面板，可在数据目录的 `owner-panel-settings.json` 中设置 `"reply_link": false`，以关闭此链接提示。

**对话中的状态页**：在支持 MCP Apps 的客户端中调用 MCP 工具 `continuity_status_panel`（`project_id` 可选，默认涵盖所有项目）会打开状态页，显示待所有者决定的问题、可能受阻及正在运行的任务、当天完成的任务和额度，并支持在页面中回答问题。模型收到的摘要不超过 2 KB。详见[对话中的状态页](mcp-app-status-panel.md)。

### 消息、增量变化与等待

收件箱保存带 ID 的消息，接收方读取后确认（ack）；它不保证唤醒任意宿主。`send` 的 `--message-id` 可省略，Continuity 会生成并返回最终 ID；显式 ID 仍是幂等键。`ack` 可按单条 ID、时间截止点或 `--all` 分批确认，确认后再归档（archive）。

```bash
continuity collaboration inbox send --project-id demo --sender worker-a --recipient controller --message-id parser-note-1 --task-id parser-fix --body '需要确认解析行为的兼容要求'
continuity collaboration inbox list --project-id demo --recipient controller
continuity collaboration inbox ack --project-id demo --recipient controller --message-id parser-note-1
continuity collaboration inbox ack --project-id demo --recipient controller --before 2026-10-20T00:00:00Z --limit 1000
continuity collaboration inbox ack --project-id demo --recipient controller --all --limit 1000
continuity collaboration inbox archive --project-id demo --recipient controller --limit 1000
continuity collaboration inbox unread --project-id demo --recipient controller --count
continuity collaboration inbox wait --project-id demo --recipient controller --follow
```

使用 changes 查看未在线期间发生的变化；使用 wait 阻塞等待执行者作业结束，减少重复读取完整账本和检查进程：

```bash
# 0 用于首次读取；后续改用返回的 next_cursor
continuity collaboration changes --project-id demo --since 0 --max-output-bytes 2048
continuity collaboration wait --project-id demo --since 0 --event attempt.finished --event attempt.timeout --event dispatch.policy-stopped --timeout-seconds 30
```

当 changes 的 `truncated` 为真时，按 `next_cursor` 继续读取，避免跳到 high-water 并遗漏中间事件。多个 event 表示“任一匹配”；wait 超时不代表执行者失败。`collaboration drift` 可检查陈旧或矛盾记录，`collaboration doctor` 可查看账本写入版本。

`inbox wait` 默认只看启动之后的新消息，避免把旧积压当成新通知；需要先处理已有未读时加 `--include-unread`。`--follow` 不设截止时间，Ctrl-C 结束；脚本重连使用返回的 `stream_cursor`。

### 执行者共享留言板

并行执行者通常无法彼此通信。同一目标下共同派发的任务卡可使用相同批次标签。留言按项目追加保存，并会在其他执行者下一次调用任意 Continuity MCP 工具时随响应送达。

```bash
# 批次标签：同批任务卡互相可见；未指定时使用任务卡的里程碑；两者均未设置时不创建批次
continuity worker dispatch --project-id demo --task-id parser-fix --model primary --batch parser-goal --background
continuity collaboration task update --project-id demo --task-id parser-fix --batch parser-goal

# 发帖：按批次、指定任务卡或指定 assignee 投递；--task-id 指定发帖人的任务卡
continuity board post --project-id demo --task-id parser-fix --text 'parse() 改为接收 options 对象，调用方需同步修改'
continuity board post --project-id demo --to parser-fix --text 'README 示例需要改成 options 对象'

# 读取：按批次分页；--ack 推进 controller 的已读游标
continuity board read --project-id demo --batch parser-goal
continuity board read --project-id demo --since 12 --ack
```

留言仅投递给同批次或 `--to` 指定任务卡／assignee 的其他作业；发帖作业不会收到自己的留言。每次工具响应最多包含 5 条留言、合计 4 KB，其余留言留待后续响应。未指定批次或收件人的留言仅能通过 `board read` 查看，不会主动推送。每条留言最多 2 KB，每个项目保留最近 200 条；每次发帖都会记录 `board.post` 变更事件。执行者身份来自运行环境（`CONTINUITY_TASK_ID`、`CONTINUITY_JOB_ID`、`CONTINUITY_ASSIGNEE`）；主控和所有者使用 `--actor` 发帖。`worker report` 列出相应作业发出和收到的留言；主控起始包按活跃批次显示未读数。MCP 使用 `continuity_plan` 的 `board.post` 和 `board.read` 动作，无需新增工具。

<a id="worker"></a>
## 执行者：派发、监督、接续与报告

派发给执行者的提示词会在任务部分开头写明任务卡 ID 和作业 ID，并说明该执行者是此任务卡唯一的执行者，须自行完成任务；创建者、派发者（`dispatcher`）、之前的执行者或模型交接均标记为历史或路由信息。此说明位于任务分隔线之后，跨任务卡共享的稳定前缀保持不变。

先在执行主机配置已获授权的原生客户端或自定义适配器。`YOUR_MODEL_ID`、worktree 和测试要求须换成实际值；配置适配器不会登录 provider。

```bash
continuity worker configure --model primary --provider codex --provider-model YOUR_MODEL_ID
continuity collaboration prompt --project-id demo --task-id parser-fix --assignee worker-a
# 预览不启动模型；确认计划后再实际派发
continuity dispatch --project-id demo --task-id parser-fix --model primary --effort high --dry-run
continuity dispatch --project-id demo --task-id parser-fix --model primary --effort high --background --timeout-seconds 86400 --idle-timeout-seconds 5400
continuity report parser-fix --project-id demo
continuity worker events --project-id demo --since-cursor 0 --follow
continuity worker events --all-projects --since-cursor 'demo:120,other:80' --follow
continuity worker events --project-id demo --since 120 --consumer controller --wait 30
continuity worker wait --project-id demo --task-id parser-fix --timeout-seconds 3600
continuity worker report --task-id parser-fix --project-id demo --offset 2048
continuity worker jobs --project-id demo --status ended
continuity collaboration reconcile --project-id demo --format brief
```

也可配置 `--provider claude`、`antigravity` 或 `custom`。共用同一账号额度的多个适配器可指定 `--account 名称`（仅作本地分组标签，不保存凭据）。按渠道限制并发时，可通过 `--channel 名称` 显式声明渠道；传入空字符串 `--channel ''` 可恢复自动推导。未声明 `--channel` 时，系统根据客户端和 `provider_model` 归类：`zai/*` 或 `glm*` → `glm`、`*deepseek*` → `deepseek`、`xai/*` 或 `*grok*` → `grok`、`gemini*` → `gemini`、`antigravity` 下的 Claude → `agclaude`、原生 `claude` → `claude`、`*gpt*`／`openai/*`／`sol`／`terra`／`astra` → `gpt`，其余为 `other`。dispatch 根据完整规则、任务正文、附件引用和有界代码路标组装提示词，并保存运行 ID、日志、原生会话引用和报告。任务卡可预先创建，也可在派发时通过 `--title/--body` 创建；未指定 worktree 时，派发会自动创建（见下文）。后台启动后，先用 wait 等待对应任务的结束事件，再读取 report。`worker jobs` 会为运行中的作业显示监督进程和模型进程的 PID、进程是否仍存活（`alive`／`gone`，依据进程启动时间识别 PID 复用；其他主机上的进程标记为 `remote`）、距最近输出的秒数，以及是否正在等待自动接续。顶层和摘要头还会显示 `waiting_for_workers`（运行中和排队中、尚未结束的派发作业总数），帮助主控判断阶段是否仍有未完成任务。

停滞巡检：状态主机上的 owner channel 大约每分钟检查一次运行中的作业，也可手动运行 `continuity worker sweep` 或通过 cron 调用。监督进程已退出的作业会标记为 `lost` 并请求唤醒主控。进程仍在运行但 30 分钟没有输出（`--silent-minutes`），或等待自动接续超过 30 分钟（`--long-wait-minutes`）的作业，会请求唤醒主控一次并记录 `job.stalled` 事件；owner channel 也会发送提醒。作业运行满 1 小时仍没有模型事件输出（例如仅有连接警告，代理可能尚未启动），或容量／限流重连累计达到 10 次时，也会请求唤醒主控一次并建议更换模型。重连错误会刷新“最后输出时间”，因此作业可能持续产生输出记录，但实际进展有限。巡检不会终止作业；作业结束时间仍由其无输出超时决定。若主控停止的作业此前持续报告容量不足或限流，相关信号会保留在 `quota report` 中（来源为 `stopped-job`）。

模型系列：Continuity 根据适配器实际调用的模型判定系列（gpt、glm、gemini、claude、deepseek、grok、other），因此不同别名的适配器也可识别。任务卡可使用 `--only-family`（可重复）将可用模型限制在指定系列，这是硬性约束。领域为 `ui` 的任务卡默认优先使用 gemini 和 claude：自动选择模型及备用模型时，这两个系列可用的情况下仅从中选择；明确指定其他系列的模型时仍会运行，派发结果会附带 `model_preference_warning` 提示。

提交身份：执行者创建的提交统一使用项目提交身份，默认取项目检出中的 `user.name`／`user.email`；也可运行 `continuity identity set --project-id P --value "姓名 <邮箱>"` 指定（使用 `identity show` 查看）。同一人员的其他身份（例如 GitHub noreply 邮箱）可通过 `identity alias --value "姓名 <邮箱>"` 登记，这些提交保持原样。本机适配器通过 `GIT_AUTHOR_*`／`GIT_COMMITTER_*` 环境变量获取该身份；在其他主机或账号上运行代理的包装脚本，可在命令中使用 `{git_author_name}`、`{git_author_email}` 转发身份。所有适配器在作业结束并取回提交前，Continuity 都会检查该作业在任务卡分支上创建的提交。检查依据是提交者（committer）：外来身份的提交会按原文件树、提交说明和时间重新创建，并将提交者改为项目身份；只有作者与该外来提交者为同一人时，作者身份才会一并调整。因此，cherry-pick 或变基引入的其他人员成果保留原作者署名。已存在于其他分支、远端分支或标签中的提交（例如拉取的协作者提交）不会修改。只有分支未被其他操作移动且不含合并提交时，才会移动任务卡分支；结果记录在 `commit_identity` 中。`continuity identity audit --project-id P` 列出身份不符的提交及包含它们的分支，并提供修复建议，不会改写共享分支。

### 一步派发与工作区

```bash
# 建卡、建工作区、启动，一次完成（MCP：continuity_worker_dispatch 传 title、body、launch=true）
continuity worker dispatch --project-id demo --task-id parser-fix --model primary --background \
  --title "修复解析器空输入" --body "空输入时返回空列表；补测试；报告改了什么、怎么验证的"
# 只创建工作区（任务卡或分支）
continuity worktree create --project-id demo --task parser-fix
continuity worktree create --project-id demo --branch spike/cache --base main
continuity worktree recipe --project-id demo
```

任务卡没有工作区时，dispatch 会先创建工作区，再启动执行者。分支名取任务卡的 `branch`；未指定时使用任务卡 ID，并从集成分支创建。若该分支已在其他 worktree 检出，则复用现有 worktree。目录为 `<项目检出>.wt/<任务卡 ID>`。`--dry-run` 仅报告计划创建的路径，不会创建文件。resume 和 handoff 不会创建工作区，必须继续使用原工作区。指定 `--no-create-worktree` 后，缺少工作区时会拒绝派发并提供相应命令。

新工作区需要的依赖和构建产物，在仓库根目录的 `continuity-worktree.toml` 里声明。这个文件从集成分支读取，执行者在自己检出里的修改不起作用，并且属于受保护路径：

```toml
[worktree]
base = "main"                                  # 新分支的起点，可省略
copy = ["node_modules", "apps/*/node_modules"] # 从项目检出复制（btrfs/xfs 上共享数据块）
link = [".env.local"]                          # 建符号链接
setup = ["pnpm install --offline --frozen-lockfile"]
timeout_seconds = 1200
```

`setup` 的命令在新工作区里按顺序执行，不经过 shell，遇到第一个失败就停止。失败时工作区会保留，dispatch 以 `failed_gate=worktree_setup` 拒绝启动，并附上输出末尾。下面这段说明的拒绝，适用于已有但不合格的工作区，以及使用 `--no-create-worktree` 的情况。

dispatch（包括 `--dry-run` 预览、resume、handoff 和队列启动）默认只接受独立的 Git worktree，因为执行者会切换分支。任务卡未指定 worktree、worktree 与项目主检出（登记的 control root／repository root，或 context 中的 integration root）的 `git rev-parse --show-toplevel` 相同，或目录不是 linked worktree（例如其他克隆的主工作树、非 Git 目录或不存在的目录）时，系统会拒绝派发且不会启动执行者。拒绝结果为结构化错误 `failed_gate=worktree_required`，包含 `reason`、可执行的 `git worktree add ...` 命令，以及将任务卡指向新 worktree 的 `task update` 命令。若任务卡分支已在 linked worktree 检出，错误会提供该路径。确有例外的项目可由主控运行 `collaboration context-set --worker-checkout-policy any-checkout`；默认值为 `isolated-worktree`，`context-show` 会显示当前策略。

需要排队而非立即启动时，用 Continuity 自己的持久队列，不再维护竞态的 filler 脚本：

```bash
continuity dispatch --project-id demo --task-id parser-fix --model primary --enqueue --request-id parser-fix-a --priority 10
continuity worker queue run --project-id demo --watch --controller controller --controller-token-file ~/.config/continuity/demo.lease
continuity worker queue status --project-id demo
continuity worker queue pause --reason 'maintenance'
continuity worker queue resume
```

同一项目和数据根下仅允许一个 queue runner 持有非阻塞单实例锁。runner 复用常规 dispatch 的任务卡、主控租约、客户端／渠道／模型容量及已观察到的 quota／cooldown 检查；容量或额度门未满足时，请求留在队列中等待；临时 429／quota／gateway 结果会经过退避后重新入队。MCP 可调用 `worker.queue.enqueue/status/pause/resume/cancel/requeue`；启动 provider 进程的 `worker.queue.run` 仅支持 CLI。入队、等待、阻塞、退避和启动均写入 change feed，供 `changes`／`wait` 和 hook 读取。`pause` 是主机级开关，不会终止运行中的执行者。`worker queue enqueue` 和 `status` 会返回 `runner.consuming`；若没有 runner 持有锁，结果会说明情况并提供启动命令（`continuity worker queue run --project-id P --watch`）。参数详见 `continuity help worker.queue.run`。

### 轮换队列租约

CLI 按顺序使用 `--controller-token-file PATH`、显式传入的旧参数、`CONTINUITY_CONTROLLER_TOKEN`。`controller acquire` 未显式指定时生成新令牌，不复用环境变量。请用自己拥有的非空普通文件（权限 `0600`，不能是符号链接），末尾可有换行。文件无效时命令直接报错。旧参数只在标准错误连接终端时触发警告。常驻队列只在启动时读取凭据；旧脚本启动的队列会保留 PID，重新执行一次以移除明文参数，但启动瞬间仍可能暴露令牌。

通过 SSH 操作时，先升级状态主机，再升级客户端。新客户端经标准输入发送令牌，旧状态主机会拒绝此类请求。

1. 全程在原主机使用原账号、项目和数据根。将下文的 `demo` 和 `controller` 换成实际值。用 `continuity worker queue status --project-id demo --format json` 记下请求 ID。等派发完成，暂时禁止自动重启。核对 `runner.pid` 属于本机该项目的旧队列，将 `PID` 替换为该数字，执行 `kill -TERM PID`（后台任务可能忽略 Ctrl+C）。确认 `runner.consuming` 为 false。不要删除或重新入队；`pause` 会影响整台主机。
2. 仅迁移启动方式时，从私有存储把当前令牌写入 `~/.config/continuity/demo.lease`，直接跳到第 3 步。令牌曾出现在进程参数中时请轮换。把旧令牌放入上述文件，在私密 Bash 终端执行以下命令。遇错即停；如果获取失败，保留两个文件，先核对持有人再重试。续租不会更换令牌。

```bash
(
  set -e
  umask 077
  lease="$HOME/.config/continuity/demo.lease"
  next=$(mktemp "$lease.XXXXXX")
  python3 -c 'import secrets; print(secrets.token_hex(16))' > "$next"
  continuity controller release --project-id demo --owner controller --controller-token-file "$lease"
  continuity controller acquire --project-id demo --owner controller --ttl-seconds 10800 --controller-token-file "$next"
  mv "$next" "$lease"
) >/dev/null
```

3. 同步更新 MCP 服务端、续租脚本和服务配置。用上面的 `worker queue run` 命令启动唯一实例，或只重启改好的服务。在另一终端复查队列状态：`runner.consuming` 应为 true，原请求 ID 应仍在队列中或已启动。到期前记得续租。

`worker events` 以换行分隔的 JSON 流输出 started、progress、completed、failed、rate-limited 和 blocked 事件，无需根据 30 分钟监控窗口推测状态。单项目 cursor 为整数；`--all-projects` 使用 `project:cursor` 对，每个事件同时返回 `stream_cursor`。连接中断后，可从最后读取的 cursor 继续。

如需读取一次状态变化，并在等待进程重启后继续，可使用 `--since CURSOR`、`--wait SECONDS` 和可选的 `--consumer NAME`。该模式返回包含 `events`、`next_cursor` 和 `timed_out` 的 JSON 批次。事件仅记录状态变化，字段包括 `job_id`、`task_id`、`model`、`old_status`、`new_status`、`failure_class`、`time` 和 `cursor`；心跳会被跳过。输出成功后，消费者 cursor 会以原子方式写入 data root。等待进程被终止时，不会确认未交付事件；使用同一消费者名称重启后可从原 cursor 读取全部变化。未指定 `--since` 时从当前末尾开始。消费者首次使用时先登记起点再等待，后续按已确认的 cursor 继续，因此首次等待期间进程退出也不会遗漏事件。读取历史时指定 `--since 0`；`--since head` 从当前末尾开始并返回当前 cursor。显式指定的 cursor 大于最新事件时会被拒绝（`failed_gate=cursor_ahead`），错误会给出当前末尾位置。消费者保存的 cursor 大于最新事件（例如变更记录被替换）时，会从当前末尾继续，并在结果中写入 `cursor_reset`。批次超过 `--max-output-bytes` 时仅返回可容纳的前几条，并标记 `truncated: true`；`next_cursor` 指向最后一条已返回事件，下一次读取从该处继续。`--wait` 超时会返回正常的空批次，退出码为 0。

执行者事件如实描述发生了什么。job 内部的重试（同一个 job 在退避后恢复或重启的瞬时失败）是 `attempt.retrying`，kind 为 `retrying`：它不是终态，不产生“已结束”通知，也不会唤醒 `worker wait`。一个 job 只结束一次，事件为 `job.completed`、`job.failed`、`job.interrupted`（被杀、收到信号、超时）或 `job.lost`，都带 `status`、`reason`、`failure_class` 和 `job_id`；同一终态仍照旧写入 `attempt.finished`（只增不改，旧消费者继续可用），它带 `job_id`，所以 `worker wait` 和 hook 通知只对 `job.*` 事件行动，每个结果一次。没有 `job_id` 的旧 `attempt.finished` 仍算终态。kind 取值：`started`、`progress`、`retrying`、`retry-scheduled`、`completed`、`failed`、`interrupted`、`timeout`、`rate-limited`、`blocked`、`lost`、`warning`（运行环境警告，见下文）；`worker wait` 只对终态 kind 唤醒：`completed`、`failed`、`interrupted`、`timeout`、`rate-limited`、`blocked`、`lost`。

`worker wait` 在模型之外阻塞：对指定 `--task-id`（可重复）、`--project-id` 或 `--all-projects` 的任何任务，等到 completed、failed、interrupted、timeout、rate-limited、blocked（或状态未知的 finished）这类终态事件才退出。默认从当前尾部开始，不重放历史；`--since-cursor` 接上一行输出的 `stream_cursor`，重启时用它才不会漏掉两次等待之间的事件。每个事件输出一行紧凑 JSON（project_id、task_id、kind、reason／failure_class、`next` 即应调用的 MCP 工具），达到 `--max-events`（默认 1）后退出码 0；`--timeout-seconds` 到时输出一行 `status: timeout` 并以退出码 3 结束（0 表示不限时）。输出即时 flush，不需要 TTY，适合作为宿主后台任务运行，进程退出才唤醒模型，避免主控反复调用 `continuity_events_wait`（单次最多 50 秒，每次返回都会让模型重读整个上下文）。

`worker report` 默认返回摘要页：报告前 2 KB、Markdown 标题（含可用于 `--offset` 的字符偏移）、总字节数和 `next_offset_chars`。`--offset N` 读取该位置起的一页（受 `--max-output-bytes` 限制），`--full` 在预算足够时返回全文。MCP `continuity_worker_report` 使用同一默认值。

`worker report` 会说明是否为最终报告：首行带 `final=true|false` 和 `job_status=`（该卡最新 job 的状态：`completed`、`failed`、`running`、`interrupted`、`lost`，卡没有 job 时为 `none`）。job 为 `running`、`dispatched`、`interrupted` 或 `lost` 时，输出以 `INTERIM report: job … ` 一行开头，避免把中间报告当作结果；MCP `continuity_worker_report` 另外返回 `final` 和 `job_status` 字段。`worker jobs` 会显示 `lost`：状态为 `running` 的 job，其 runner 和执行者进程都已不存在（pid 加记录的启动标识；pid 被复用视为已不存在），且最近一次启动或心跳早于 10 秒心跳间隔的两倍，就记为 `lost`（事件 `job.lost`，reason `process-lost`），对应 attempt 按中断收尾，卡片与其他中断 attempt 一样转为 blocked，并释放它的派发预留，不再占用 client 容量。`worker jobs` 和 `worker dispatch` 都会做这项检查；`worker jobs --status running` 不会列出 lost 的 job，`--status lost` 或 `--status ended` 会。其他主机上的 job 不会被判为 lost；job 内部退避重试期间 runner 仍存活，因此保持 running。

job 结束时，Continuity 把这次 job 的输出（`output.jsonl`，含任务内的重试与续跑）流式读一遍，得到用量：按类别的 token（输入、缓存命中、缓存写入、输出、推理）、缓存命中率、轮次、工具调用（总数／失败）、命令数、改动文件数、重试与自动续跑次数、总时长与活跃秒数，写进 `result.json`、`job.json` 和 job 索引。Codex 按 `turn.completed.usage` 逐轮累加；Claude stream-json 取 `result.usage`（没有 result 行时才用各条 message 的 usage 之和）；agy 的 `result.usage` 按会话累计，取每个会话的最后一项。Codex 的 `input_tokens` 已含缓存命中，Claude 与 agy 单列，比较时用 `prompt_tokens`（全部输入）和 `total_tokens`；失败的轮次不上报用量，也不记作 0。`worker jobs` 每行和 `worker report` 首行之后各显示一行（`usage: in=… cached=… …`），主控唤醒消息带一行缩短形式；适配器没有上报用量时写 `tokens=unreported`，日志超过 16 MB 被截断时写 `partial=true`。

同一份记录还产出行为告警，只告警，不改变 job 的结果：`## Behaviour` 一节追加到该 job 自己的报告文件，`worker report` 在正文之前列出，并记一条 `task.diagnostics` 事件。`behaviour/repeated-failure`：同一条命令背靠背失败至少 3 次且输出相同；`behaviour/untested-change`：已完成的 job 改动了代码或配置，而最后一次改动之后既没有运行测试或检查命令（项目登记的 verify／check 命令，以及 pytest、`python -m unittest`、npm／pnpm／yarn test、cargo test、go test、dotnet test、ctest、make test 等常见运行器，包括包在 ssh、flock、timeout 或 `bash -c` 里的），也没有运行被改动的脚本；只构建、只改文档不算；`behaviour/tool-loop`：连续至少 5 次完全相同的工具调用且每次结果相同。输出每次都在变的状态轮询和带 `sleep` 的等待不算循环。

同一次读取还记下执行者打开了什么，作为 `reads` 与 `usage` 一起写进 `result.json`、`job.json`、job 索引和 job 历史：命令打开或搜索的文件（`cat`、`less`、`more`、`nl`、`head`、`tail`、不带 `-i` 的 `sed`、`awk`、带显式文件路径的 `rg`／`grep`、`git show REF:path`、`git cat-file -p REF:path`），按仓库的写法命名，即对照该 job 的 worktree 和项目登记的根目录，相对路径就按仓库路径计；Continuity MCP 调用按工具计数，`continuity_plan` 按其 action 计；加载的技能（agy 的 `read_file` 与 Claude 的 `Read` 读取 `SKILL.md`、Claude 的 `Skill` 工具，或读取它的命令；Codex exec JSON 没有技能事件，因此只有命令读取时才会出现）；按摘要读取的规则长文附件；以及该数据包投递的规则 id，派发时记为 `rules_delivered`（较早的 job 从其提示文件的规则标记读取）。每个 job 最多保留 60 个路径、64 个工具、32 个技能和 128 个规则 id，文档优先，放不下的只计数。提交信息、重定向、here-document 正文或测试运行里的路径不算读取。

执行者通过 `continuity_report_final`（MCP）或 `collaboration task update --report-file` 带 `--commit` 收尾时，以及 job 结束时，Continuity 会把卡片分支和汇报、卡片 `commit` 字段中提到的提交 fetch 回项目权威仓库（注册的 `repository_root`），写入 `refs/continuity/<task>/<job>`；卡片分支能快进时同时更新 `refs/heads/<branch>`，不能快进、分支被任意 worktree 检出、或权威仓库有未完成的 rebase/merge 时不覆盖并在报告中说明。同一对象库（linked worktree）不需要 fetch，直接校验。回取只用本机 `git fetch`，不 push、不改工作区、不动当前检出分支；校验以权威仓库 `git cat-file -e <sha>^{commit}` 成功为准，失败写进报告附注并记录事件 `worker.commits-fetch-failed`，不影响报告保存。

`mode=review` 的卡片在 `report_final`（及 `task update --status ready-for-review --report-file`）时校验报告中的 JSON 结论块（`{"verdict": "accept"|"changes-needed"|"reject", "findings": [{"severity": "...", "file": "...", "line": 1, "summary": "..."}], "not_verified": ["..."]}`）：格式缺失或非法时会要求执行者修正，最多修正 2 次，第 3 次仍不合法则将卡片标记为 `blocked` 并记录原因。`task show` 与看板（`continuity board`／`continuity web`）直接渲染结论、findings 与 `not_verified`。

`continuity collaboration reconcile --project-id P [--root DIR] [--integration-ref REF] [--stale-days 3] [--format brief]` 对照 git 和 job 检查卡片，默认只读。它会建议：记录的 commit 已是集成线（默认项目集成根的 `refs/heads/main`）祖先的卡 → `merged`；`ready-for-review` 且评审卡（lane 为 `review`、点名该卡）已完成并给出 accept 结论 → `ready-to-merge`；`active` 且没有运行中的 job、`--stale-days` 天内无更新 → `stale`。每条建议附带可执行的命令，`--format brief` 下每条一行。`--apply --actor A [--reason 文本] [--task-id T …]` 只记录 `merged` 类建议（状态 `merged`、`landed_commit`，并写入带 actor 与 reason 的 `task.reconciled` 事件）；合入 ready 的卡、处理 stale 的卡仍是显式的 `task update` 命令。

supervisor 记录 attempt 的开始、心跳、无输出时长、结束原因、退出码与超时，并在启动后采样实际 cwd、Git HEAD 和 PID 身份。成功退出本身不会把卡片推进待评审：只有当前执行者在该 attempt 中明确提交 `report_final`、`review_request` 或 `task update --status ready-for-review` 才进入待评审；已待评审或已完成的状态保持不变。成功退出但未提交时卡片回到 `active`（`dispatched` 也转为 `active`），清空阻塞原因，并设置 `exit_without_submit` 和控制器待处理的 `next_action`；owner 面板仍将其列为进行中并显示控制器提示。失败／中断仍进入阻塞。迟到的旧 attempt 不能覆盖新运行，控制器唤醒仍会发出。`job.json` 与 `worker-jobs.json` 同步保存 running／终态和 exit_code，不再只能从 result 文件猜结束。

每个 job 还记录执行者实际所在的运行环境。ananicy 这类守护进程会在进程启动后按名字改调度类，而子进程继承调度类、nice、凭据和 cgroup，因此通过 ssh 启动的执行者可能全程运行在 SCHED_IDLE 而无人察觉，基准和 netem 结果随之失效。supervisor 在执行者进程启动时立刻采一次，之后每 5 秒（心跳之前）再采，结束时用最后一次：调度类（`os.sched_getscheduler`）、nice、ionice（可得时）、cgroup（`/proc/<pid>/cgroup`）、CapEff 中的 CAP_NET_ADMIN／CAP_SYS_ADMIN 位、能否创建 netns（`unshare -rn true`，在派发进程里探测，执行者继承同样的凭据）、CPU 亲和。样本写进 `job.json`（`runtime_env`、`runtime_env_samples`、`runtime_env_check`）、`result.json`、`attempt.started`／`attempt.finished`／`job.*` 事件和有界 job 历史；与上一次不同的样本写事件 `attempt.runtime-env-changed`，启动后采样发现卡片声明的需求不满足时写一次 `attempt.runtime-env-unmet`（kind `warning`，`reason` 列出不满足的需求）。`worker jobs` 每行带 `runtime_env`、`runtime_env_status`（启动后检查 met／unmet／unknown）和 `runtime_requirements`；`worker report` 首行之后多两行：`runtime_env sched=… nice=… ionice=… netns=… cap_net_admin=… cpus=… cgroup=…`，以及卡片有需求时的 `runtime_requirements requires=… preflight=<状态>/<动作> after_start=<状态> [unmet=…]`。`worker events` 把 `dispatch.runtime-env-refused` 归为 `blocked`，把警告、忽略和启动后的变化／不满足归为 kind `warning`；`worker wait` 仍只对终态唤醒。非 Linux 平台采不到的字段记 unknown，不报错；探测本身失败也不会让执行者失败，只在结果里记 `runtime_sampling_error`。`--ignore-runtime-requirements` 与队列 `--enqueue` 一起持久化，由 queue runner 启动时生效。

```bash
continuity collaboration task update --project-id demo --task-id parser-fix --requires normal-sched --requires netns --requires-policy reject
continuity collaboration context-set --project-id demo --integration-root /srv/repo --worker-requirements-policy warn
continuity dispatch --project-id demo --task-id parser-fix --model primary --background --ignore-runtime-requirements
continuity worker jobs --project-id demo --status ended
```

dispatch／resume 使用派发安全事件的派生索引：首次升级顺序回填一次，之后只读 change log 的新增尾部。索引损坏或日志替换时会从权威 JSONL 重建；不需要手工删除历史，也不会因为“索引不存在”跳过拒绝门。

主机崩溃或重启后先用 `continuity controller reservations --project-id demo --state stale` 查看遗留 job。确认重启后，在持有 controller lease 时执行 `controller reconcile-host --apply --reason …`；它只清理 host／boot 或主机身份变化证明为 stale 的 reservation。stale 不再占用容量。

没有配置渠道或模型上限时，容量行为与原版一致：外层客户端族上限（如 `codex=5`）按“当前项目 + host + profile + client-family”生效。多个渠道共用同一客户端时（如 GPT、GLM、DeepSeek、Grok 共用 `codex`，Gemini 与 Antigravity Claude 共用 `antigravity`），可在主控租约（`controller acquire/renew`）或主机级配置（`controller host-capacity`）中设置 `channel:NAME=N`（简写 `--channel-limit NAME=N`）与单模型子上限 `model:NAME=N`（简写 `--model-limit NAME=N`），外层客户端族上限继续作为总兜底。渠道和模型在当前主机跨所有已注册项目合并计数；上限设为 `0` 表示暂停该渠道或模型的新派发（`0/0`），`controller host-capacity --remove-limit KEY` 移除某条主机上限。派发超限时拒绝信息给出当前占用／上限、各项目分布和下一步命令；队列任务遇到上限继续留在队列等待。`controller status` 与 `worker jobs`（含 `--format brief` 及 MCP `continuity_worker_jobs`）统一输出各渠道与模型的 `live/limit`，并一并列出按账号暂停（`account_pauses`）的状态和恢复时间。

从外部 `channel-limits.conf`（如 `gpt=5`、`model.sol=3`、`glm=3`、`deepseek=3`、`grok=1`、`gemini=3`、`agclaude=2`）迁移到原生容量门时，推荐写入主机级配置一次生效，也可写入单项目租约：

```bash
continuity worker configure --model deepseek --provider codex --provider-model deepseek/deepseek-chat --channel deepseek
continuity controller host-capacity --project-id demo --owner controller \
  --host-client-limit codex=14 \
  --channel-limit gpt=5 --model-limit sol=3 \
  --channel-limit glm=3 --channel-limit deepseek=3 \
  --channel-limit grok=1 --channel-limit gemini=3 --channel-limit agclaude=2
continuity controller host-capacity --project-id demo --owner controller --channel-limit glm=3 --remove-limit model:sol
continuity controller acquire --project-id demo --owner controller --ttl-seconds 10800 \
  --client-limit codex=14 --channel-limit gpt=5 --model-limit sol=3
continuity controller status --project-id demo --format brief
continuity worker jobs --project-id demo --status running --format brief
```

注意：`controller host-capacity` 与租约容量均为本地声明与预留计数，只管理当前数据根下的协作派发，不查询远端账号真实剩余配额。

```bash
continuity worker resume --project-id demo --task-id parser-fix --continuation '从已保存的进度继续并先核对已有测试结果' --background
```

执行方续跑使用 **worker resume**；顶层 resume 属于高级 State 恢复。原生续跑需要适配器支持及所属机器／profile 的会话引用；不把账号或线程目录搬到另一台机器尝试恢复。effort 原样透传，实际支持由适配器决定；新任务总时长／空闲默认 24 小时／90 分钟，可单独覆盖。usage limit 是 quota exhaustion，不是内容策略拒绝：声明了 `--account` 的适配器按账号暂停同账号全部适配器（未声明的按 origin／model 暂停，已有按模型记录继续兼容）；若错误信息或官方订阅快照给出未来 reset，过重置时刻后下次读取或派发会自动解除暂停并写入带原因的 `dispatch.health-resumed` 事件，reset 后优先续跑原线程；没有可用 reset 时保持暂停，待核对后用 `dispatch-health clear`（支持 `--account` 或 `--model`）解除。旧版误标的 job 会在证据仍可读时追加分类更正。

续跑前会检查空转轮次。每个 job 在派发时记录当时的 worktree HEAD、卡片报告里的数字和证据文件引用、verification 记录数；一轮（同一张卡的一次已结束 attempt）是否空转，取决于从它的起点到下一次 attempt 起点（最近一轮则到当前）之间 HEAD 是否有新提交、任务卡是否新增 verification 记录、报告是否出现此前没有的数字或证据文件引用（git 对象 id、日期和时间戳不计入数字）。最近两轮都已结束且都是空转时，`worker resume` 拒绝启动，返回结构化错误 `failed_gate=empty_rounds`，消息里逐轮列出提交数、verification 记录数、新数字和新证据文件数作为依据，并提示换做法或用 `worker handoff` 换模型；拒绝写入 change feed 事件 `dispatch.resume-refused`。确需再运行一轮时添加 `--force --force-reason '…'`，原因写入 `dispatch.resume-forced`，每次续跑都需单独说明理由。`--dry-run` 预览同样报告拒绝但不写事件；未提交的改动不算进展；升级前派发的 attempt 没有起点快照，不参与判断。

运行中的执行者可以接收主控的补充要求。`worker amend` 把一条带序号和时间的修订写进卡片详情（有界保留最近 16 条，每条最多 1000 字符），并记录 `task.amended` 事件：

```bash
continuity worker amend --project-id demo --task-id parser-fix --text '接口 JSON 保留旧字段' --actor lead
```

卡片有运行中的 job 时，修订标记为待投递；执行者下一次调用任意 Continuity MCP 工具（例如 `continuity_progress`）时，回复顶层的 `amendments` 会带上这些修订和一句要求先阅读并应用的说明，随后记为已投递到该 job。没有运行中的 job 时，命令会说明这一点并打印可带上该修订的 `worker resume` 命令；resume 的 continuation 自动包含未投递的修订。`worker report` 与 `task show` 会列出修订及投递状态。

HTTP 401／403、Cloudflare／代理拦截页和 gateway 错误不会被通用的“policy”字样升级成内容拒绝；只有明确的模型安全标记才算 `policy-review`。旧 job 仍误标时，主控复核后可执行 `continuity worker clear-policy-review --task-id … --job-id job-… --actor … --reason …`，留下单次可审计更正并允许原线程显式 resume。

已有启动脚本可用 `collaboration run --task-id … --assignee … -- <命令>` 或使用 `supervisor run` 为任意命令记录运行信息。`supervisor daemon` 目前是执行主机上的单轮存活核对，不是自动部署的常驻服务；没有运行中 binding 时不会重放全部历史。临时错误可按有限 retry 和项目级显式 fallback 处理：`worker fallback-policy set --model primary --candidate secondary`。认证失败与内容策略拒绝不自动换渠道重试。`worker completion-hook` 可异步启动本机 argv，只记录 receipt，不阻塞执行者；它不是远程唤醒。要在任务结束时叫醒主控会话（包括在另一台机器上的 T3（T3 Code 客户端）会话），请使用[主控唤醒](#主控唤醒)中的 `controller wake-relay setup`。

执行者结束本轮时，如果它启动的后台工作仍在运行，任务不会记为 completed。判断依据是 agy 流里已开始、未结束的工具步骤，或报告末尾说明正在等待构建／测试／任务完成；同一进程会话里留下的进程只在这两种情况下才算（先等待 3 秒，让执行者自身的辅助进程退出），否则仅在结果的 `background_leftovers` 中记录。默认策略是等待这些进程结束（最多 `max_wait_seconds`，并受 job 总时长约束），然后在同一会话里续跑一次，告诉模型哪些已结束、哪些仍在运行；同一 job 最多自动续跑 `max_resumes` 次（默认 2）。超过次数、策略为 `nonterminal`，或者报告只是说“在等待 …”但未发现任何仍在运行的工作时，job 以 interrupted 结束，`failure_class=waiting-on-background`，卡片转为 blocked 并唤醒主控，结果里带续跑命令。用 `setsid` 或守护进程方式脱离会话的进程无法被检测到。

```bash
continuity worker background-policy show --project-id demo
continuity worker background-policy set --project-id demo --mode resume --max-resumes 2 --max-wait-seconds 3600
continuity worker background-policy set --project-id demo --mode nonterminal   # 不自动续跑，交给主控
continuity worker background-policy set --project-id demo --mode off           # 恢复旧行为
```

需要让执行者对 shared canonical repository 只读时，可在项目 context 中显式设置 `--worker-write-policy canonical-read-only` 和重复的 `--canonical-repository-root`。Continuity 在 worker PATH 放置 Git wrapper，拦截 push／update-ref／receive-pack。它是防误操作，不是安全沙箱：绝对路径调用、其他程序或宿主权限仍可能绕过。`--worker-checkout-policy isolated-worktree|any-checkout` 设置派发时对卡片 worktree 的要求（见上文“执行者”一节），默认 `isolated-worktree`。

### Antigravity CLI（agy）

`agy` 与 codex、claude 并列，是原生执行者：用执行主机上 `agy` 自己的登录、模型和额度，不经其他网关。执行者在卡片的 worktree 里运行，续跑沿用同一个 agy 会话。

```bash
continuity worker configure --model ag-flash --provider antigravity --provider-model gemini-3.8-flash --official-subscription
continuity dispatch --project-id demo --task-id parser-fix --model ag-flash --effort low --background
continuity quota refresh --project-id demo --provider antigravity --model ag-flash
continuity agy inspect --json
continuity agy install --dry-run
continuity agy install
continuity agy status
```

- 配置时会核对 `--provider-model` 在 `agy models` 里；可以写基础 ID（`gemini-3.8-flash`），也可以写带 effort 后缀的 ID（`gemini-4-neon-high`），后者只能用该 effort。effort 取 low、medium、high、xhigh，`max` 按 xhigh 发送。
- `quota refresh` 读 `agy -p /usage`，按模型所在的组（以及单独计额的模型）取剩余最少的窗口，连读三次取最紧的一次，因为 `/usage` 偶尔返回较旧的数据。加了 `--official-subscription` 的 adapter 在派发前会检查这条记录。
- `agy inspect` 读取版本、模型列表、当前模型与 effort、设置、hooks、skills、自定义 agent、G1 余额和额度；这些斜杠命令在本地执行，不调用模型。
- `agy install` 默认安装到当前工作区。用 `--workspace DIR` 指定执行者的检出目录，也可在所属主机上显式选择 `--scope global`。`agy mcp-install` 仍可用于只注册主 MCP 服务的配置。

<a id="mcp"></a>
## MCP 与插件：模型工具接入

CLI 是实际能力入口，**MCP 是让模型调用这些能力的工具接口，插件负责把 MCP、skills 或 hooks 装进宿主**。安装哪个插件决定你会看到什么，不必全装，也不要与相同服务的手工 MCP 配置重复注册。

MCP 是宿主管理的本地 stdio 子进程；主机重启或宿主 kill 后，Continuity 状态库不会自行拉起它。重连新 MCP 前可继续走 CLI／SSH；`collaboration doctor` 会明确这一生命周期边界。

| 接入包 | 自动提供什么 | 适合谁 |
|---|---|---|
| Codex plugin `continuity-plane` | 会话／压缩等生命周期 hooks；不注册 MCP | 只需要自动接续与提醒 |
| Codex plugin `continuity-plane-search` | `continuity-search-mcp`，一个代码检索工具 | 只想让 AI 做有界 lookup；启用 `continuity-plane-state` 后不需要 |
| Codex plugin `continuity-plane-state` | `continuity-mcp`：Todo／协作工具与高级 State 工具 | 让 AI 直接管理卡片、规则、交接等；普通规划不需 State claim |
| Claude Code plugin `continuity-plane` | 协作 skill、生命周期 hooks，以及 continuity MCP | 同一插件接入规划、检索和自动接续 |
| Antigravity CLI plugin `continuity-plane` | 共享协作 skill、生命周期 hooks 和 continuity MCP | 在一个工作区接入规划、检索和恢复 |
| 其他支持 stdio MCP 的客户端 | 手工接入下方的 server | 不依赖某个插件市场或模型 |

### 安装插件

先安装 CLI，再选择宿主。以下是支持这些命令的 Codex CLI 的完整选择：

```bash
# hooks；规划、State 与代码检索
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.56
codex plugin add continuity-plane@continuity-plane
codex plugin add continuity-plane-state@continuity-plane
```

只要代码检索、不要其他工具时，用 `codex plugin add continuity-plane-search@continuity-plane` 代替 `continuity-plane-state`。

也可在宿主插件浏览器选择同名组件。安装后检查 `/hooks` 并信任当前 hook 定义；安装本身不等于已获信任。[官方机制](https://developers.openai.com/plugins/build/plugins)与版本切换步骤见[部署说明](deployment.md)。

Claude Code 在实际使用的 profile 下安装：

```bash
claude plugin marketplace add skyhua0224/continuity-plane
claude plugin install continuity-plane@continuity-plane --scope user
claude plugin list
```

多个 Claude profile 分别安装／验收。远端状态使用 bridge 模式时按[SSH 部署](deployment.md#控制端与状态端分离)配置，不重复启用本地插件 hook。CLI 升级不会自动刷新插件缓存或已连接 MCP；检查包版本、插件版本和新 MCP 的 serverInfo.version，必要时重连或新开会话。

短时 provider 限流（429、“rate limit”且没有很长的 reset）会先在同一会话上做有界退避续跑（3 次，基础 10 秒，单次最长 30 秒，总等待不超过 120 秒；`--rate-limit-retries N`、`--rate-limit-backoff-seconds S`，`0` 关闭）。只有额度耗尽、reset 超出该预算或反复失败才转到 fallback 模型，事件文本为 `fallback from X (rate-limit) -> Y`。尚无已记录线程的会话无法续跑，会直接 fallback。

没有 fallback 模型的 job，在这些短续跑用完后，遇到限流（rate-limit）、容量不足（capacity），或额度耗尽但 6 小时内会恢复（quota-exhausted 且带 `available_at`）时，不再直接以失败结束：监督进程按 provider 给的 retry-after／reset 时间等待（没有时从 60 秒起指数退避，单次最长 15 分钟），然后用一段简短的续跑提示自动恢复同一会话。自动续跑默认最多 3 次（`--auto-resume-attempts N`，`0` 关闭），总时长不超过 job 的 `--timeout-seconds`（从第一次尝试算起）。每次自动续跑都记在结果的 `auto_resume` 列表里（`attempt`、`reason`、`waited_seconds`、`at`、`resume_at`），并写一条 `mode=auto-resume` 的 `attempt.retry-scheduled` 事件，`message` 为“waiting for rate-limit; resuming the same session at …”；等待期间 `worker jobs` 的 `auto_resume_waiting` 和 `worker report` 的 `auto_resume waiting` 行给出原因和恢复时间，卡片的 blocked 原因也写明恢复时间。等待中的 job 仍可用 `worker stop` 结束。reset 超过 6 小时、次数用完或 job 超时则照常结束，结果里的 `auto_resume_stopped` 说明原因。

job 失败时，结果里的 `error_excerpt` 是 provider 最后报出的错误：从 Codex JSONL 的 `error`／`turn.failed`、Claude 的错误结果、agy 的 ERROR 结果或适配器打印的诊断行中取最内层的人类可读消息，压成一行，最多约 600 字节，例如 `Provider error 400: gpt-x requires Responses for tool calls; this account only supports Chat Completions`。它同时出现在 `worker jobs`、`worker report`（`last_error` 行）、卡片的 blocked 原因、`job.*` 事件和主控唤醒消息里，不必再打开原始输出。provider 以 HTTP 400 `invalid_request_error`、“requires Responses”“only supports Chat Completions”、模型不存在／不可用／不支持、不支持的参数等理由拒绝请求时，`failure_class` 为 `provider-config`：不重试、不计入空转轮次、不算 `permanent`；`next_actions` 给出两条路：用 `continuity worker configure` 修正适配器（wire API 或 provider 模型），或用 `worker handoff` 把卡片交给其他模型。401／403 仍归为 `authentication`；同时出现限流或容量信号时按限流或容量处理。

换模型时 resume 按设计会被拒绝，请用 handoff：

```bash
continuity worker handoff --project-id demo --task-id parser-fix --to-model other --continuation '接着跑解析器测试' --dry-run
continuity worker handoff --project-id demo --task-id parser-fix --to-model other --continuation '接着跑解析器测试' --background
```

新 attempt 走普通 dispatch 门禁和 controller 租约（卡改派给 `worker-<model>`），收到的开头包含 worktree 路径、分支与 HEAD、未提交改动的 `git status --short` 与 diffstat、上一份报告摘录和你的续作说明；change log 记录 `dispatch.handoff`，含 `from_model`、`to_model` 与 `reason`。旧模型的私有会话不会被搬运。MCP 工具为 `continuity_worker_handoff`（默认只预览，`launch=true` 才启动；可按名称调用，`CONTINUITY_MCP_TOOLSET=full` 时才出现在列表中）。

上一次 attempt 还在运行时，handoff 会拒绝。模型卡住（比如 provider 一直报容量已满、反复重连）时，先停掉它：

```bash
continuity worker stop --project-id demo --task-id parser-fix --reason '模型容量已满，两小时没有改动' --controller lead --controller-token-file ~/.config/continuity/demo.lease
```

`worker stop` 需要主控租约和原因。它在 job 目录写入停止请求；job 的监督进程在下一次轮询时向执行者的进程组发 SIGTERM，10 秒后仍未退出则 SIGKILL。job 以 `failure_class=stopped` 结束：不重试，不计入空转轮次，提交照常取回，派发方验证跳过。命令默认等 30 秒（`--wait-seconds`），结束后返回 `status=stopped` 和接下来的 handoff 命令；change log 记录 `worker.stop-requested`。

作业结束后的派发方验证由两条主控命令管理，两者都只作用于本项目：

```bash
continuity worker verify --project-id demo --task-id parser-fix --controller lead --controller-token-file "$TOKEN_FILE"
continuity worker verify-stop --project-id demo --task-id parser-fix --controller lead --controller-token-file "$TOKEN_FILE" --reason '该提交已被取代'
```

`worker verify` 在作业自己的 worktree 里重新运行验证。worktree 必须无改动、HEAD 等于作业记录的提交，且任务卡没有进行中的预留；否则拒绝并说明原因。命令会等到验证结束，耗时较长时请放到后台，不要用带超时的 shell 强行结束：被强制结束后，原进程确已退出时，同一主机上的下一次 `worker verify` 会自动接手。`worker verify-stop` 结束正在运行的验证，记为 `stopped`（绝不算通过）并保留停止前已看到的失败；没有失败的停止或被占用轮次的记录不计入失败提交。

同一主机一次只运行一套验证。前一个作业长时间没有进展时，后面的作业会记为“未验证”，可稍后用 `worker verify` 补验。没有改动 worktree 的作业，只有该提交已有完整通过的记录时才不运行验证。从执行主机取回结果失败时，改动情况显示为未知并给出原因，验证照常运行。

### 验证门禁：评判改动的规则不受改动影响

Alpha52 起，卡片转为 `completed` 或 `merged` 时会经过验证门禁。规则写在仓库根的 `continuity-checks.toml`，只从集成 ref（默认 `refs/heads/main`）读取；执行者分支里的同名文件不会被读到，所以一次改动放宽不了评判它的规则。

```toml
guarded = ["schemas/**"]      # 追加受保护路径；内置已包含 tests/、CI 工作流、AGENTS.md、CLAUDE.md 等
unguarded = ["CLAUDE.md"]     # 从内置列表移除（规则文件本身移除不了）

[[verify]]
name = "unit"
command = "python -m unittest discover -s tests -q"   # 不经 shell，按 shlex 拆分
timeout_seconds = 900

[[checklist]]
id = "tmp-age-cleaning"
paths = ["**/*.sh"]           # diff 里改到的文件
pattern = "/var/tmp"          # diff 新增的行；两者都写时都要命中
check = "/var/tmp 下的长期文件 30 天后会被清理"
source = "parser regression review"
```

门禁检查三项内容，均绑定在任务卡当前的提交上：

- **受保护的检查是否被修改。** job 结束时，派发方对比集成 ref 与执行者提交，记下被修改、删除或改名的受保护文件；新增测试不算。主控确认后用 `continuity task update --task-id T --accept-check-changes "原因" --actor <主控> --controller-token-file ~/.config/continuity/demo.lease` 接受。
- **派发方是否亲自验证。** job 结束、提交取回后，派发方在执行者的 checkout 里运行 `verify` 命令，结果记为 `dispatcher-observed`。执行者自报的测试结果仍然保存，但不满足门禁。`worker report` 和 `task show` 显示印记，例如 `verification: 2/2 checks passed (dispatcher)`；验证仍在运行时显示 `running`。临时换命令：`continuity worker dispatch … --verify unit='python -m pytest -q'`（需要主控租约，可重复）。同一张卡在三个不同提交上验证都失败时，再次派发在 enforce 下被拒绝（`failed_gate=verify_failures`），需要所有者决定。
- **审查是否针对当前提交。** `continuity_review_request` 记录被审提交和 diff 基线，正文附 diff 统计与命中的清单条目（最多 10 条）。审查报告第一行写 `Verdict: accept` 或 `Verdict: changes-needed`；任务卡之后更换了提交时，审查自动过期，`task show` 标出 `review stale`。

门禁有三档，用 `continuity collaboration context-set … --verification-gate observe|enforce|off` 设置：

| 档位 | 行为 |
|---|---|
| `observe`（默认） | 记录 `completion_gate`（`would-refuse`）和事件 `task.verification-gate`，照常完成 |
| `enforce` | 有缺口时拒绝（`failed_gate=verification_gate`）；主控可用 `--unverified-reason "原因"` 记录放行；owner 在频道里确认完成视为人工验收 |
| `off` | 不评估 |

建议先使用 observe 模式记录一段时间的结果，再检查误报情况后切换到 enforce。没有提交的任务卡（调研、决策）没有可验证对象，不受门禁影响。

策略拒绝仅依据 provider 错误事件和普通诊断行判断，不依据工具输出（例如执行者读取的源码）。provider 给出不带时区的 reset 时间（`... will reset at 2026-10-29 15:31:01`）时，按本机时区解析；冷却会在相应时间到期。

### MCP 具体能调用什么

Alpha36 起，日常操作都有独立的类型化工具，参数由 CLI 定义自动生成，执行路径和守卫与 CLI 相同。`project_id` 和身份默认取自环境（`CONTINUITY_PROJECT_ID`、`CONTINUITY_TASK_ID`、`CONTINUITY_ASSIGNEE`）或当前目录所在的已登记项目；每个结果都带 `next`，提示通常的下一步调用。

未传 `project_id` 时依次查找：`CONTINUITY_PROJECT_ID`；客户端在 `initialize` 声明 `roots` 能力时，服务端在 `notifications/initialized` 和 `notifications/roots/list_changed` 之后发 `roots/list`，第一个能对应到已登记项目的 `file://` 根作为默认项目（经 `ssh 主机 continuity-mcp` 启动的远程服务端也因此能找到项目；服务端不等待回答，客户端不回答时静默跳过，原地升级后沿用并重新请求）；然后是当前目录；最后是唯一的已登记项目。查找目录时，精确登记的根优先，其次取最深的已登记上级目录；链接 worktree 按其 Git 公共目录对应的主检出或已绑定的控制根查找。`continuity_plan` 只采用客户端根这一项默认。

`continuity_task_add`（以及 `continuity_plan(action='task.add')`）不传 `assignee` 时，新卡一律为未指派的 `queued`，不再自动指派给调用者；调用者仍记为创建者。显式传 `assignee`、`task.claim`、`todo.activate` 照常指派。

| 工具 | 什么时候用 | 对应 CLI |
|---|---|---|
| `continuity_start` | 会话开始、压缩后或收到任务时：一次返回自己的任务卡、未读消息和最近变化 | `collaboration packet` + `inbox list` + `task show` |
| `continuity_task_add` | 拆分工作；`body` 必填，写清做什么、范围和验收 | `collaboration task add` |
| `continuity_task_update` | 状态、下一步、负责人、分支、提交或正文变化 | `collaboration task update` |
| `continuity_task_show`／`continuity_task_list` | 查看单张任务卡／按条件列出任务卡 | `collaboration task show／list` |
| `continuity_handoff_write`／`continuity_handoff_show` | 停下或压缩前写交接／接手时读交接 | `handoff write／show` |
| `continuity_worker_dispatch` | 派给执行者；默认只预览，`launch=true` 才后台启动 | `dispatch --dry-run`／`--background` |
| `continuity_worker_jobs`／`continuity_worker_report` | 看运行列表／读某张卡的报告 | `worker jobs`／`worker report` |
| `continuity_events_wait` | 按持久游标读取执行者状态变化并等待最多 50 秒；用 `since`、`wait`、`timeout_seconds`、`consumer` 控制游标和等待；不返回心跳 | `worker events --since`／`--wait`／`--consumer` |
| `continuity_progress` | 执行者在里程碑记录进度 | `collaboration task update --next-action` |
| `continuity_report_final` | 执行者收尾：保存报告、写检查结果、标为待评审、通知派发者 | `task update --report-file --verification-json` + `inbox send` |
| `continuity_review_request` | 为已完成的任务卡创建评审任务卡：绑定当前提交与 diff 基线，并附上匹配的清单条目；同一提交只创建一张（`force_new` 可另建，`allow_no_commit` 允许没有提交的任务卡） | 无等价命令；`task add` 创建的评审任务卡不绑定提交 |

下表列出自 Alpha35 起提供的工具，当前版本仍可用：

| 工具 | 用途／例子 |
|---|---|
| `continuity_help` | 按 topic 查询真实参数，例如 todo.compile、task.add、rules.export |
| `continuity_plan` | action 选择 Todo、task、inbox、rules、reference、handoff、lesson、session、changes、wait、batch／decision、usage，以及 `worker.prepare` 预览等操作 |
| `continuity_collaboration`／`continuity_collaboration_packet` | 读取协作视图、派给自己的任务入口；不建立 State 写绑定 |
| `continuity_todo_compile`、`continuity_todo_list`、`continuity_todo_complete`、`continuity_todo_block`、`continuity_todo_link`、`continuity_todo_activate` | Todo 的直接工具入口；也可统一走 continuity_plan |
| `continuity_inbox` | 发送、读取、单条／批量确认和归档持久消息；`send` 可自动生成 ID，错误返回结构化 `failed_gate` |
| `continuity_context_lookup` | 有界符号／路径检索，默认 brief；首次调用才加载检索代码。`continuity-search-mcp` 只提供这一个工具，原有配置继续可用 |
| `continuity_resume`、`continuity_inspect` | 绑定恢复入口／只读检查高级 State |
| `continuity_checkpoint`、`continuity_autorun` | 创建／验证 checkpoint，或从已验证现场继续当前 Work |
| `continuity_work_activate`、`continuity_work_complete`、`continuity_work_transition`、`continuity_claim_recover` | State Work 生命周期与租约；权威写入有 revision／授权／验证门 |

例如让 Agent 调 continuity_plan，参数如下；这与 CLI 的 todo from-cards 使用同一合同：

```json
{"action":"todo.from-cards","project_id":"demo","format":"brief","parameters":{"assignee":"worker-a"}}
```

查代码则调用 continuity_context_lookup，root 是代码所在主机上的绝对路径：

```json
{"root":"/workspace/project","query":"parse_message","format":"brief","max_results":5,"max_output_bytes":1024}
```

MCP 并未把所有 CLI 命令变成远程执行入口：**dispatch／worker resume、适配器配置、supervisor 和 controller run 目前走 CLI**。模型可在已有 shell 权限和用户授权内运行它们，规划 MCP 自己不启动 provider，也不执行 Git 合入／部署。

不用插件时，在客户端的 MCP 配置处添加；这是宿主配置片段，不是执行一次就能完成的 shell 命令：

```json
{
  "mcpServers": {
    "continuity": {"command":"continuity-mcp","args":[]}
  }
}
```

状态在另一台主机时，用 `continuity-mcp --proxy ssh://HOST` 作为宿主的 MCP 命令：本机代理缓存工具列表、断线自动重连，宿主的列表不再因 SSH 抖动而变。见 [部署](deployment.md#稳定的-mcp-over-ssh)。

<a id="hooks"></a>
## Hooks：哪些是自动发生的

| 事件 | Codex | Claude Code | Antigravity CLI | Continuity 做什么 |
|---|---|---|---|---|
| SessionStart | 支持 | 支持 | 通过 `injectSteps` 注入恢复入口和更新提示 | 读取有界恢复入口，提示有意义的变化；不要求先重读完整历史 |
| PreCompact | 支持 | 支持 | `Stop` 保存有界的轮末存档 | 保存下一步、约束、验证入口及主控工作现场；有 State 时按合同 checkpoint |
| PostCompact | 按宿主支持的恢复路径校验／恢复 | 校验；由 SessionStart(compact) 注入 | 启动或下一轮第一次调用时校验 | 同一代接续去重，避免每次都重复塞入上下文 |
| UserPromptSubmit | 支持 | 支持 | `PreInvocation` 识别新一轮输入 | 有界规划提示、明确清单处理和变化提醒；任务卡工作流不会强制创建第二份 Todo |
| PreToolUse | 支持 | 只匹配 `Agent\|Task` | 直接返回 `allow`，无需执行 Continuity 策略检查 | Codex 的轻量边界提示，不是任意 shell／Git 的强制防护；Claude Code 中用于建立原生子代理卡片 |
| PostToolUse | 支持 | 支持 | 记录工具活动，提醒在下一次 `PreInvocation` 注入 | 有界观测与已变化的结束／阻塞／规则提醒 |
| Stop | 支持 | 支持 | 保存交接并返回 `allow` | 收尾与接续检查；不把一次停止推断成验证或评审通过 |
| SubagentStart／SubagentStop | 本插件不提供 | 支持 | 宿主无对应 hook | 记录原生子代理的观察事件；不凭此推断 PID、退出码、成功或完整报告。SubagentStop 为原生子代理卡片带回有界的最终答复 |
| PostToolUseFailure | — | 只匹配 `Agent\|Task` | — | 原生子代理调用失败时把卡片置为 blocked |
| PostInvocation | — | — | Continuity 未注册 | 提醒在调用前注入 |
| StopFailure | — | 支持 | 观测 `terminationReason=ERROR` 的 `Stop` | 记录错误停止事件 |
| SessionEnd／Notification | — | 支持 | 宿主无对应 hook | 在支持的宿主中观测会话结束或配置的额度提示 |

Antigravity CLI 1.5.13 自行压缩对话，其 hook 合同没有压缩事件。Continuity 在 `Stop` 保存同一格式的有界交接，在会话启动或下一轮第一次调用时校验并注入。1.5.13 用 `--conversation` 续接时会直接进入 `PreInvocation`。宿主提供初始步数时，可用它区分连续两轮内容相同的输入。参阅 [Antigravity hooks 合同](https://antigravity.google/docs/hooks/?tab=cli)。

自 Alpha35 起，插件与源码交接包含 SessionEnd，并提供可续读的执行者事件、inbox wait／unread、作业终态和实际 checkout 观测。[交接实现](field-workflows.md#development-source-controller-recovery-and-change-consumers)说明交接读取时的观察、consumer／ack、派发快照校验和 task 命令别名。安装旧版本不会自动获得这些行为；需升级并重连宿主。

结束提醒仅覆盖会话工作目录所属的项目。要接收其他项目的事件，须将项目 ID 写入 `CONTINUITY_WATCH_PROJECTS`（以逗号分隔），或运行 `continuity session bind --project-id P --provider claude --session-id OWN_SESSION_ID --task-id T --role controller`，声明本会话为该项目主控。多个主控使用相同的 `claude-opus` 等名称时，持有 controller lease 不会自动将会话加入项目。每个作业结果仅提醒一次：`attempt.finished`、`job.*` 重复事件，以及 `job.lost` 后的 `job.completed` 会合并为一条最终结果通知。

Skill 为 Agent 提供可按需加载的协作方法；MCP 是可调用工具；hook 是在上述时间点运行的程序。它们作用不同。提醒只在有变化时给出，不能保证唤醒任何离线会话。只有在 supervisor 下运行的执行者才有对应的受管运行记录。

自动接续恢复已记录的现场，不保证从未写入卡片／交接的想法也被完整捕获。

**原生子代理任务卡。** Claude Code 会话在已注册项目中使用 `Agent` 工具（2.1.63 之前称为 `Task`）启动原生子代理时，Continuity 会为每次运行创建一张任务卡；重复或乱序的 hook 事件不会导致重复创建：

- 标题取自 `tool_input.description`，正文取自 `tool_input.prompt`（截到 4 KB）；lane 为 `native`，mode 为 `patch`，assignee 为 `claude-subagent:<subagent_type>`，`created_by` 为会话自身的 assignee。任务卡详情的 `origin` 记录 `kind=native-subagent`；会话、tool use 和 agent ID 仅保存 sha256。
- 前台运行从 `PostToolUse` 的 `tool_response.content` 获取答复；后台运行（`status=async_launched`）在 `SubagentStop` 时使用 `last_assistant_message` 收尾。该字段为空时，仅读取 `agent_transcript_path` 末尾 256 KB 中的最后一条助手文本。通过 `SubagentHandback` 交回的报告优先。答复截取至 4 KB 后写入任务卡报告。
- 收尾状态是 `ready-for-review`，不是 `completed`，由主控验收。任务卡的 `verification` 和报告都写明 `native subagent; not verified by Continuity`：没有派发方运行的检查、diagnostics 或评审。验收时完成门禁将此项列为缺口，`observe` 模式记为 `would-refuse`，`enforce` 模式要求所有者验收或使用 `--unverified-reason`。
- `tool_use_id` 与 `agentId` 由 `PostToolUse` 精确关联。旧版宿主的后台启动若没有回传 `agentId`，`SubagentStop` 会按同类型、最早启动的顺序尽力匹配，并在 `origin.correlation` 记 `best-effort-type-and-order`。
- 每个会话每小时最多建 30 张，超过的写一次 `native-card.rate-limited` 事件后不再建卡。项目级开关：`continuity collaboration context-set --project-id P --integration-root R --native-subagent-cards off|on`，默认开启，`context-show` 显示 `native_subagent_cards`。
- 经 SSH 桥转发时，答复只在本会话一天内调用过 `Agent`／`Task` 时才过桥，transcript 路径和正文不出本机；桥配置里写 `"forward_subagent_answers": false` 可以只建卡不带答复。`continuity bridge install` 和插件的 hooks 已包含 `PreToolUse`、`PostToolUseFailure`（matcher `Agent|Task`）和 `SubagentStop`，重复安装不会重复写入。

宿主必须实际加载并允许 hooks。`CONTINUITY_DISABLED=1` 可临时关闭；可用 doctor 检查版本与入口，再核对真实保存／恢复事件。配置安装成功、受控回调通过、自然发生的压缩／子代理生命周期，是不同证据。

<a id="context"></a>
## 代码检索与节省上下文

```bash
# 查询当前仓库的真实符号和路径
continuity context index --root .
continuity context lookup --root . --query parse_message --format brief --max-output-bytes 1024
continuity context search --root . --query 'parse_message' --path-prefix src --format brief --max-output-bytes 2048
continuity context dependents --root . --query include/parser.h --format brief
```

把符号／路径替换为仓库实际内容。索引针对 Git tracked 文件，返回位置与有界摘录；C/C++ 的包含关系、CMake 链接关系等可用于反向依赖查询和目录聚合。派卡时也可附代码路标。它不是完整编译器语义调用图；空命中后用窄范围搜索，不反复查询同一个空结果。

brief 不携带完整 JSON 哈希回执；需要机器处理时使用支持的 `--format json`。列表、结果数、输出字节各按命令 help 设置；packet 等旧子命令不接受所有通用 budget 参数。分页变化流必须消费 `next_cursor`，而不是把被裁剪内容当作没有发生。

<a id="knowledge"></a>
## 规则、记忆、资料与教训

| 记录 | 保存什么 | 何时用 |
|---|---|---|
| rules | 全局／项目约束、受众、版本和哈希长文附件 | 每个执行方／审查方需要一致的规则 |
| memory | 有作用域的术语、别名与释义 | 同一个词、缩写或中文简称需要一致理解；不是整个聊天记忆库 |
| reference | 标准、官方 OS／库文档、参考仓库的版本、章节和采用依据 | 实现前查一手来源，保留看过和采用过什么 |
| lesson | 项目经验、教训及更正来源 | 避免更换会话或模型后重复同一错误 |

```bash
# 规则正文与代码索引独立管理
continuity collaboration rule-add --project-id demo --rule-id focused-change --audience worker --text '修改限定在任务范围；报告实际验证及未验证项'
continuity rules export --project-id demo --audience worker --format text
continuity rules usage --project-id demo --since 30d
continuity memory add --project-id demo --scope project --entity-id debug-build --alias '调试构建' --statement '本项目的 Debug 构建配置' --source '项目构建说明'
continuity reference add --project-id demo --reference-id python-json --title 'Python JSON 官方文档' --source https://docs.python.org/3/library/json.html --kind official-library
continuity lesson list --project-id demo
```

规则可按执行者（worker）／评审者（reviewer）／主控（controller）或泳道选择；`rules history/affected` 查修订和哪些在途执行者仍持有旧版，`rules attachment` 按哈希读取长文。完整 rules export 不静默丢规则，超出预算会明确要求调整。`collaboration prompt` 统一组装规则、卡片正文和附件引用。

`rules export` 的 JSON 顶层为 `project_id`、`audience`、`rules`、`rule_count`、`rules_digest`、`complete` 和 `export_command`；`rules` 只列 active 规则，每条带 `rule_id`、`text`、`audience`、`status`、`revision`、`updated_at`、`scope`，以及可选的 `class`、`domains`、`kind`、`enforced_by`、`source`、`evidence_at` 和 `attachment`。默认 `--audience worker` 只含 audience 为 `all` 或 `worker` 的规则，controller 规则（audience `controller`）不会出现，这常是“导出里少了一条主控规则”的原因；用 `--audience controller` 查看主控视图，或用 `--audience all` 显式导出所有受众和泳道。`rules show --project-id ID --rule-id ID` 按 ID 返回单条规则的正文和元数据（含已退役规则），不经过受众筛选。

`rules import` 接入已有规则清单；`rules check-mirror` 检查生成的规则文件是否漂移。snapshot-export／snapshot-import 用于明确选择的规则快照往返，不自动同步整份原生 profile。

规则元数据和按领域领取：`rules update` 可设置 `--class always|domain`、重复的 `--domain`、`--kind judgement|enforced`、`--enforced-by CHECK_ID`、`--source` 和 `--evidence-at YYYY-MM-DD`。`enforced` 规则必须指向集成 ref 中 `continuity-checks.toml` 的检查，并在检查存在后不再作为 prose 注入。`rules context --project-id ID --role worker|collaborator|controller [--task TASK]` 一次返回匹配的 always 与领域规则，超出角色预算（执行者 8 KB，其中 always 4 KB；主控 16 KB）的规则照常投递并标记 `over_budget`，由 `rules lint` 提示精简，不会按顺序静默丢弃；主控起始包只带规则条数和读取命令。`rules context-policy --all-rules` 为项目启用全量规则回退。`rules lint --project-id ID` 检查重复、死引用、缺元数据、过期证据和生成副本；`--strict` 将 warning 也视为失败。CLI 默认输出文本，每条一行：`<存放该规则的 rules.json>:<该规则条目所在行>: <severity> [<code>] rule <id>: <说明>; fix: <修法>; why: <原因>`，always 预算这类项目级问题指向 rules.json，生成副本指向副本文件中的行；最后一行是 `N errors, M warnings`。`--format json` 保持 JSON（含 path、line、why），MCP 仍返回 JSON，退出码不变。任务卡可用重复的 `--domain` 指定领域，否则使用泳道和 milestone。

内置规则包随包数据发布。`rules pack list [--project-id ID]` 列出规则包；带项目时同时显示已启用的规则条数。`rules pack enable humanize-code --project-id ID [--domain 标签]` 以 `class=domain`、audience `reviewer`、domains `review` 加指定标签、`source=pack:humanize-code@1` 写入审查清单规则，重复执行不会产生新版本。`rules pack disable humanize-code --project-id ID` 退役这些规则并保留历史。审查卡（泳道 `review`）和指定领域的 collaborator 角色通过 `rules context` 收到这些规则；领域之外的普通执行者提示不会收到。

`rules usage --project-id P [--since 30d] [--min-jobs 20] [--format text|json]` 列出窗口内已结束 job 实际读取的内容。按规则：收到它的 job 数，以及其中读过它点名的文件、目录、技能或附件的 job 数（不点名任何文件的规则无法判断，也不会被标记）。按文档（任意层级的规则簿文件 `AGENTS.md`、`CLAUDE.md`、`MASTER.md`、`STATUS.md`，以及 `docs/` 目录下的文本文件）和按技能：打开它的 job 数，除以可能打开它的 job 数，即在该路径最近一次加入 Git 之后派发的 job，Git 无法判断时取全部 job。按 Continuity MCP 工具：调用次数和使用它的 job 数。投递或可用的 job 数达到 20（`--min-jobs`）却一次也没被打开的规则或文档，标记为 never opened。`--rescan` 对窗口内既没有用量也没有 reads 的已结束 job 读取一次输出，并把结果保存在它们的记录上（仅 CLI）；自身数据包没有携带规则的续跑 job，沿用其续接的那次 job 的规则。MCP 通过 `continuity_plan(action="rules.usage")` 读取同一报告。

执行者与评审者提示还会附带长度受限的风格参照：目标文件最近的五条提交标题，以及同目录下按名称、大小和导入重叠程度选出的 1–2 个邻近模块。检出没有 Git 历史时整段省略，总长度约 600 字节。

已有 source-index.tsv 可用 `reference import-tsv/export-tsv` 显式往返，不覆盖冲突或已有导出文件；`reference record` 另行登记真实阅读／采用。登记 URL 不证明读过、版本最新或方案正确。上述记录默认在外部数据根，不要求把账号数据或原始会话加入 Git。

<a id="handoff"></a>
## 主控交接与未了事项

主控计划不必散落在私有会话里。共享 handoff 保存当前批次、顺序、在途工作、待决事项和下一步；commitment 保存已承诺但尚未完成的事项。

```bash
continuity handoff write --project-id demo --plan '先修解析器回归，再安排独立复核' --next-action '核对 worker 的报告与实际检查' --pending '兼容性取舍待负责人决定'
continuity handoff show --project-id demo
continuity collaboration commitment-add --project-id demo --commitment-id compatibility-decision --text '等待负责人确认兼容性要求'
continuity collaboration commitment-list --project-id demo
```

通过 `collaboration context-set --integration-base main` 设置项目级默认实现基线；它不同于权威集成 HEAD，也不同于某个 checkout 的 HEAD。仓库 `.continuity/controller-profile.json` 中锁定的 `integration_base` 也可作为项目默认值。组装 worker prompt 时会自动携带该 base 及可用的权威 HEAD，并明确它只是实现起点，不授予 merge、push、deploy 或所有权。`session bind` 把原生会话声明为主控或执行方，并关联 task／batch。压缩前和批次记录后的共享现场刷新遵守角色与租约；刷新失败会保留告警，不把旧文件当新现场。

`handoff show` 在预算不足时先保留待决事项、阻塞卡、失败／中断 attempt 和“报告已写但卡未更新”，普通 changes 后丢弃。快速 handoff write 会记录当前 change cursor，后续 show 只处理该边界后的新事件；旧交接没有 cursor 时写一次新交接即可。brief 的 unread 明确表示未确认 inbox 消息数，并给出批量 ack 与 archive 命令；确认只移出 unread，archive 才移到可恢复归档。

`handoff show` 现在最多保留 4 KiB 的 `plan`（此前输出被截断时只剩 640 字节，brief 为 300 字符）。`--max-output-bytes` 很小时仍会与其他字段一起缩短，且排在待决事项和阻塞／失败项之后。

<a id="verification"></a>
## 验证、合入批次与决定

### 检查与诊断

在 `continuity-checks.toml` 里用 `[[check]]` 登记检查（`id`、`command`、`paths`、`severity`、`format` 为 `diagnostics`、`regex` 或 `exit-code`，可选 `fix` 与 `why`）。`continuity check` 只运行路径匹配本次改动的检查，`--all` 运行全部；有错误时返回 1。

```bash
continuity check
continuity check --all --format json
continuity check stats --project-id demo --since 30d
```

诊断统一为 `路径:行号: error|warning [检查 id] 说明`，后面跟修复建议和原因。执行者交付 `ready-for-review`（命令行或 `continuity_report_final`）时，诊断会被写进报告；验证门为 `enforce` 时有错误就拒绝交付（`failed_gate=diagnostics`）。派发方在任务结束后也会自己跑一遍。`check stats` 按检查、执行者和模型统计违规次数。

`continuity lint-diff` 只分析本次改动新增的行：`--base` 指定对比的 ref，默认取项目登记的集成 ref，没有则用 `main`。它把评审时反复被删掉的写法作为警告（`[hygiene/<code>]`）打出来，退出码为 0：

- `restating-comment`：复述它所描述的那行代码的注释。注释的内容词（标识符按 snake_case／camelCase 拆分并小写，去掉语言关键字、虚词和 `self`／`cls`）至少 60% 且不少于 2 个出现在那行代码里。
- `forwarding-wrapper`：函数体只有一条 `return` 或调用，且每个实参都是原样传入的自身参数。
- `swallowed-exception`：`except:`、`except Exception:`、`except BaseException:` 的分支只有 `pass`、`...` 或 `continue`，附近也没有解释原因的注释。
- `magic-number`：行内数字字面量，绝对值 ≥ 100，或 60、3600、86400 这类秒数；UPPER_CASE 常量赋值、关键字参数默认值、作除数的单位换算和测试文件不报。
- `unused-helper`：新函数在仓库里除定义行外没有任何引用；带装饰器的函数和 `test_*`、`setUp`、`visit_*` 这类由框架按名字调用的函数跳过。
- `near-duplicate`：新函数与同文件或同目录里另一个函数的归一化 AST（标识符替换为占位符，保留字面量）相似度 ≥ 90%，且至少 20 个节点；测试文件不比较。

Python 规则读取新文件的 AST，只报落在新增行上的节点；JS/TS、Go、Rust、C/C++、C# 只对注释和数字做 token 启发式判断，其余规则跳过。

```bash
continuity lint-diff
continuity lint-diff --base main --format json
```

在 `continuity-checks.toml` 里以 `severity = "warning"`、`format = "diagnostics"` 登记后，`continuity check` 会在改动匹配 `paths` 时运行它，每条诊断带各自的 `hygiene/<code>`。

报告可作为附件保存到卡片，而不是只能在日志里查。手工执行也可提交：

```bash
# 这里填写该任务真实的最终报告文件
continuity collaboration task update --project-id demo --task-id parser-fix --status ready-for-review --report-file /persistent/path/report.md
continuity collaboration task show --project-id demo --task-id parser-fix --include-report --format brief
continuity help batch-add
continuity help decision-add
```

报告路径须是真实文件。branch、commit、landed_commit、released_in 分别保存相应 Git 事实；`--verification-json` 把 checks 与 unverified 分开，并把验证绑定到真实 commit。`batch-add` 记录一批卡、基线、结果提交、门结果和 metrics；`decision-add` 保存实际批准来源、例外与更正，status-render 可生成投影。

证据齐备时 task update 可一次提交元数据并标记 merged；`task merged … --batch …` 可使用已有批次记录。两者都不执行 Git 合并、快进或推送。缺少证据时会被拒绝并说明原因；override 需要记录 reason，不能靠元数据伪造用户批准。非代码 decision 可以不绑定 commit；一旦提供 commit，仍进行严格对象 ID 校验。

<a id="usage"></a>
## 计量、模型推荐与可用性

```bash
continuity observe report --project-id demo
continuity collaboration scenarios
continuity collaboration recommend --project-id demo --scenario quick-triage --busy-model grok
continuity quota report --project-id demo
continuity dispatch-health show --project-id demo --format brief
continuity worker usage --project-id demo --since 7d --by model
continuity worker usage --all-projects --since all --rescan
```

observe 区分实际返回字节、hook 注入、估计替代输出、索引缓存和 provider token／提示词缓存；净字节可以为负。实际 usage 需在所属机器／profile 原地从明确指定的 Claude／Codex 会话记录读入，保存计数而非原始会话文本。绑定 session 后才能从绑定基线计算 task／batch 增量；没有来源、价格或对照数据时保持未知，不把缓存命中率当作因果省 token。

窗口有效利用率、两次压缩之间的工作量等纵向收益，仍需真实会话对照验证，不能由这些计数直接推导。

下面仅在该会话的所属机器／profile 执行，替换成自己的真实会话 ID 和本地文件：

```bash
# 原地采集，不把别的机器的账号或原始会话复制过来
continuity session bind --project-id demo --provider claude --session-id OWN_SESSION_ID --task-id parser-fix --role worker
continuity observe ingest-usage --root . --provider claude --session-id OWN_SESSION_ID --transcript /path/on/owner/session.jsonl
```

recommend 用场景、任务适配、实际运行次数／时长与已记录 cooldown 提供建议；日常池与高成本专家池分开，可限定 eligible-model 或明确忙碌／不可用模型。它不自动派发，不保证所有模型刚好均分，也不能获知未记录的账号容量。quota 记录已知额度、可用性与明确批准的交接，不提供自动查询 Claude 原生额度的承诺。

`worker usage` 汇总已结束 job 的用量：`--by model`（默认）、`card` 或 `assignee` 分组，`--since` 取 `7d`、`12h`、`90m`、带时区的 ISO 时间或 `all`。每组给出 job 数、完成／失败数、总 token 与中位数、缓存命中率、时长中位数和失败工具调用比例；没有上报用量的 job 单独计数，不按 0 计入。`--rescan` 读取窗口内尚未存用量的已结束 job 的输出并保存结果（仅 CLI）。MCP 通过 `continuity_plan(action="worker.usage")` 读取同一报告。

`quota record` 缺少正式订阅声明时，错误会直接指出需要 `--official-subscription`，避免把 token 计数误当订阅额度。执行者观察到明确 usage limit 且有 reset 时自动写入该 origin／model 的 quota 记录；无可用 reset 时只暂停并保持 unknown，不伪造恢复时间。

`quota report` 还会按已配置模型列出 `model_status`：记录中的运行作业数量、最近一次额度／限流／容量／认证错误（时间、类别、单行摘要，以及已知时的 `available_at`；来源为 dispatch-health 或最近的作业结果）和已记录的订阅计数。没有计数的模型（例如通过包装适配器接入的模型）会明确显示剩余额度未知；此时最近一次 provider 错误是唯一信号。每个模型只保留最近一条错误。账户级 `account_readings` 与状态面板使用相同的配置来源和标签，显示用量百分比、窗口重置时间和读数时长。读数缓存未满 30 分钟时不会重新查询来源。若 `quota_labels` 将模型映射到账户标签，模型行会引用相应账户读数。过期计数会标记为“last reading expired at reset”，不会显示为 0% 剩余。文本格式先列账户读数，再列有运行作业、未过期计数或近 7 天 provider 限制错误的模型，并统计其余模型。输出超过字节预算时只省略完整行，并以 `... N more rows; use --format json` 结尾。JSON 输出的默认上限为 65,536 字节；`--max-output-bytes` 可调整 JSON 和文本输出的字节上限。`--format` 默认值为 `json`；文本格式示例可使用 `continuity quota report --project-id demo --format text`。

`dispatch-health show` 现在解释暂停的 failure class、provider reason、task／attempt、观察时间、reset、所属 `account`（及同账号适配器列表）与到期自动恢复原因，`dispatch-health clear` 支持按 `--account` 或 `--model` 清除；容量作用域也随 `controller status`／`reservations` 输出。

<a id="advanced"></a>
## 所有者通知通道

`notify` 把任务概况、需要所有者处理的事和审批发到 Telegram，所有者的回复和按钮选择再写回协作 inbox。也可以同时或只发到飞书、钉钉、企业微信等 webhook。这是可选功能，默认不启用。

```bash
# 令牌放在只有当前用户能读的文件里；bind 打印一次性链接，在手机上打开并发送即可绑定
continuity notify bind --token-file ~/.config/continuity/telegram-bot-token --project demo --recipient controller
continuity notify service install   # 登录后自动运行；也可以前台运行 continuity notify serve
continuity notify status
continuity notify send --text "构建完成" --option "继续" --option "暂停"
continuity notify action --title "确认部署窗口" --detail "请确认今晚是否可以部署" --step "回复时间"
continuity notify stage --title "第一阶段" --summary "已完成接口和测试" --next "开始集成"
```

`bind` 只接受在私聊里发送一次性代码的账号，并在终端确认后保存；已知 Telegram 用户 ID 时也可以用 `notify configure --owner-id`。`unbind` 停用 Telegram，其他设置保留。

### Webhook 通知

安装可选依赖 `pip install 'continuity-plane[webhooks]'` 后，主动发出的通知、提问、阶段报告和提醒会以纯文本同时发到 webhook，使用 [Apprise](https://github.com/caronc/apprise)。飞书、钉钉、企业微信、Lark、Slack、Discord 可以直接使用后台复制的 webhook 地址，其他服务使用 Apprise URL，例如 Teams `workflows://`、ntfy `ntfys://`、Bark `barks://`、邮件 `mailtos://` 和通用 `jsons://`。

```bash
# 地址里含有凭据，只保存在只有当前用户能读的文件里，配置只记录文件路径
continuity notify sink add --name feishu --url-file ~/.config/continuity/feishu.url
continuity notify sink test --name feishu
continuity notify sink remove --name feishu
# 不用 Telegram 时：只配置项目，再添加 webhook
continuity notify configure --project demo --recipient controller
```

`--project all` 让通道跟随所有已登记的项目，包括之后才登记的：通道每一轮都会发现新项目，话题模式下为它新建一个话题。可以和具体项目一起写，具体项目排在前面，第一个是默认项目：`--project continuity-plane --project all`。

Webhook 是单向的：按钮显示为可选项列表，回答在 Telegram 或 `notify answer` 完成。对 Telegram 命令的回复和消息编辑不转发。飞书机器人不要开启签名校验，可改用关键词或 IP 白名单；钉钉的签名密钥写成地址参数 `&secret=SEC...`。

### 运行与平台

`serve` 是单个长轮询进程，不开放入站端口，同一台机器只运行一个，重复启动会直接退出。`service install` 在 Linux 写 systemd 用户服务，在 macOS 写 launchd agent，在 Windows 写当前用户的登录启动项，不需要管理员权限；后台运行时日志写在数据目录的 `owner-channel/serve.log`。Windows 原生可以直接安装运行，令牌和地址文件放在用户目录下，由用户目录的权限保护。

通道只接受配置的所有者在私聊里发来的消息，其他来源一律忽略。在 Telegram 里可用 `/status`、`/panel`、`/list`、`/waiting`、`/report`、`/timers`，定时报告用 `/every 09:00`、`/every 2h` 或 `/in 30m` 添加。

### 显示

- 按钮按用途着色：批准为绿色，拒绝和故障为红色，主要操作为蓝色。处理过的按钮变灰并保留当时的选择，例如“✅ 部分批准 / ☑ 提交 / ☐ 推送”。
- 时间按所有者手机的时区和语言显示，相对时间会自动更新。长内容默认折叠。
- 阶段报告、完成汇总、进度报告和故障提醒是富文本消息（标题、表格、可展开段落）。API 或客户端不支持时退回普通格式；webhook 始终收到纯文本。
- `/status` 可以置顶；之后每 5 分钟检查一次，并在内容变化时更新原消息。`/panel` 发送置顶的小组件面板：选择项目可切换项目，选择任务可打开对应任务卡，选择刷新可获取最新数据。小组件只在私聊中显示，不能转发或复制。
- 回复转发后，所有者的消息上出现 👀；接收方读取后变为 👌。
- 中风险审批的二次确认是一条只有所有者看得到的临时消息。它只用于确认，消失或取消都不改变任何决定。
- 在 @BotFather 为机器人启用话题模式后，通道会为每个项目创建一个话题。该项目的任务卡、提问、审批和报告会发送到对应话题；在话题中发送的消息会转发给该项目。未启用话题模式时，所有消息仍位于同一对话中。

无需调用 `notify` 命令即可发送消息：`collaboration inbox send --recipient owner` 的正文可以是纯文本，也可以是带 `"owner_card":1` 的 JSON 任务卡，支持自定义按钮、`action`、`stage` 和 `approval`。所有者回复消息时，回复内容会连同原文返回发送方。

Agent 需要所有者决定时用 `continuity_ask_owner`（默认工具列表之外，可按名称调用）或下面的命令。worker/reviewer（或设置了 `CONTINUITY_TASK_ID` 的会话）默认先把问题发到主控 inbox，由主控决定是否询问所有者；可用 `context-set --worker-owner-questions off|controller-first` 设置项目策略。问题持久保存，手机和命令行看到同一份，第一个回答生效，答案以 inbox 消息回到提问方，到期未答时提问方会收到通知。记录答案必须明确指定来源：`answered_by=owner` 表示转述所有者原话，`answered_by=controller` 表示主控自行决定；主控代答会明确标记为“主控代答”，不会唤醒提问方，也不能把过期问题改成已回答。

```bash
continuity notify ask --project demo --asker controller --question "今晚可以部署吗？" --option "可以" --option "不行"
continuity notify questions --project demo
continuity notify answer --project demo --question-id q-0123456789 --text "可以" --answered-by owner
```

任务失败、中断或阻塞时，通道会发送提醒；任务完成情况按项目每小时汇总，23 点至 8 点仅发送失败通知。通知可附带任务卡和阶段报告的实测数据及附件：jpg、jpeg、png、webp 图片（≤10 MB），gif 动画、mp4 视频（各 ≤50 MB），每张任务卡最多 20 个附件。附件必须来自 `notify configure --evidence-root` 指定的目录。发送失败的附件会逐项说明原因：所有者看到文件名和原因（不显示路径），任务卡发起者会在 inbox 收到完整路径、原因和支持的格式；`notify stage --file` 按原文件名和原内容发送 zip、pdf、docx、xlsx、pptx 以及原图、原视频（各 ≤50 MB，与 `--image` 合计最多 20 个），文件名像凭据的文件和含有这类文件的 zip 会被拒绝。`notify stage` 带附件时，结果包含 `attachments`。遇到 Telegram 限流时，通道会按服务端给出的等待时间重试。`--wake project=命令` 可配置唤醒命令；消息通过 stdin 传入，不经 shell 执行。标记 `resume_on_answer` 的问题和审批会在收到回答后请求唤醒；其他回复仅排队，所有者可通过按钮请求唤醒。

审批只记录决定，由申请方执行：低风险点一次，中风险需要二次确认，高风险目前不能在通道内批准。带 `items` 的审批可以只批准其中几项。决定写入变更记录。通道不执行 shell，也不持有主控权限。消息只应包含摘要，不要发送代码、日志、路径或密钥。Telegram 的 bot 对话不是端到端加密。

<a id="控制者唤醒"></a>
## 主控唤醒

换到新的 T3 线程后，在新会话中把旧租约令牌放入 `CONTINUITY_CONTROLLER_TOKEN`，再执行 `continuity controller takeover --project-id demo --from previous --owner current`。接管会核对旧持有人、更换令牌、把唤醒消息转到新线程，并记录 `controller.handoff` 事件。请私下保存命令行返回的新令牌并更新 MCP 服务端环境。仅当令牌遗失时，项目所有者才应使用 `--owner-override`，事件会记录这次操作。`controller acquire` 和接管都优先使用 `--wake-target THREAD`，其次读取 `T3CODE_THREAD_ID`。接管必须指定线程，首次获取租约时未指定则保留原路由。

通过桥接身份调用时，在可信的 MCP 服务端设置 `CONTINUITY_CONTROLLER_TOKEN`。不要把租约令牌放进会被客户端记录的参数。服务端验证项目租约后才以持有人身份执行。目标不匹配时，`controller start` 和派发结果会显示修复命令。尚无目标时，启动结果会显示设置命令。登记线程不会安装中继，在新主机上请先运行一次设置命令。

最简单的接入：在主控所在的 T3 会话里运行一条命令。它读取本会话的 `T3CODE_THREAD_ID`，用 `t3 thread show` 确认线程存在，在状态主机上登记目标（`--remote`），以 `t3` 的绝对路径安装常驻 relay，再给本线程发一条“已连接”的测试消息：

```bash
continuity controller wake-relay setup --project-id demo --remote state-host --remote-root /srv/project --owner CONTROLLER --controller-token-file ~/.config/continuity/demo.lease
```

主控起始包（`controller start`）会写出 `waiting_for_workers`（运行中／排队中作业数）、`unacknowledged_job_ends`（未投递或尚未读取报告确认的作业结束通知）和 `handoff_age_days`；交接超过 2 天时多一行 `STALE HANDOFF` 警告，列出交接之后集成 ref 上的提交数、最多 8 条提交标题和期间改动过的卡片数。项目没有登记唤醒目标时多一行 `NO WAKE TARGET`，说明执行者完成不会推送到本会话，并给出上面的 setup 命令。这些行都是可选内容，起始包预算不够时最先省略提交标题，不会因此变成 `needs-expansion`。

状态和会话位于同一台机器时，省略 `--remote` 与 `--remote-root`；仅登记而不安装服务时使用 `--no-service`，不发送测试消息时使用 `--no-test`。测试消息经过真实链路：setup 在状态主机上记录一条测试唤醒请求，待已安装的服务完成投递后才报告 `ready`；超时则报告 `attention` 并给出读取日志的命令。每个项目安装一个独立服务（`continuity-controller-wake-relay-<项目>`），再为另一个项目运行 setup 不会覆盖它；重新安装会重启服务，结果里的 `replaced` 说明是否替换了原有配置。下面是各步骤单独使用的命令。

执行者的 job 进入终态（completed、failed、interrupted、lost）时，收尾只往本地变更记录追加一条 `controller.wake-requested`（job、task、model、状态、failure_class、汇报摘要首行、下一步该调用的工具），并写入一条状态为 `pending` 的唤醒投递记录，不联系主控主机，也不阻塞执行者。独立的 `wake-relay` 按 `wake_event_id` 幂等认领与重试待投递记录，按项目登记的目标投递：投递成功转为 `sent` 并写 `controller.wake-delivered`（含从 job 结束算起的延迟），失败保持 `pending`、写 `controller.wake-failed` 并从 `--retry-delay-seconds` 起指数退避重试，上限 `--max-retry-delay-seconds`；主控读取 `worker report` 时转为 `acknowledged`（写 `controller.wake-acknowledged`），同卡发起新执行或关闭时旧的未确认记录转为 `superseded`。`controller start` 与 `inbox` 会列出尚未投递或尚未确认的作业结束通知。

```bash
# 1. 登记目标（不保存凭据；有主控租约时只有租约持有者可改）
continuity controller wake-target set --project-id demo --type t3-thread --thread THREAD_ID
continuity controller wake-target set --project-id demo --type command --argv-json '["/usr/local/bin/send-to-controller", "-"]'
continuity controller wake-target show --project-id demo
continuity controller wake-target clear --project-id demo
# 2. 投递：在状态主机前台跑一次，或常驻轮询（默认 20 秒窗口内的结束事件合并为一条、每条作业一行）
continuity controller wake-relay --project-id demo --once --group-window-seconds 20
continuity controller wake-relay --all-projects
# 3. 登录后常驻（systemd 用户服务 / launchd / Windows Run），日志在数据目录的 controller-wake-relay/serve.log
continuity controller wake-relay service install --project-id demo --t3-executable /absolute/path/t3
continuity controller wake-relay service status
continuity controller wake-relay service uninstall
```

`t3-thread` 类型执行 `t3 thread send <thread> -`，消息从 stdin 传入。执行的程序由 relay 所在主机决定，而非状态主机上登记的目标：relay 用自己的 `--t3-executable`（默认是 PATH 上的 `t3`；登录服务无法获得完整的 PATH，安装服务时请提供绝对路径），目标里登记的路径不会被执行；线程 ID 只接受普通标识符。`command` 类型执行登记的 argv，同样从 stdin 读消息，但只有 relay 用 `--allow-command-targets` 启动时才会执行，否则记录一条说明原因的 `wake-failed`。这样状态主机上的目标即使被改，也不能让主控主机运行其他程序。argv 中不允许出现 token、password 等赋值，认证由 relay 所在主机原生提供。

主控会话在另一台机器时，relay 在主控主机上运行，用 `--remote` 让认领和回写经 SSH 落到状态主机，投递在本地完成：

```bash
continuity controller wake-relay --project-id demo --remote state-host --remote-root /srv/project
continuity controller wake-relay service install --project-id demo --remote state-host --remote-root /srv/project --t3-executable /absolute/path/t3
```

`--remote-root` 必须是状态主机上登记的项目 root，状态主机需安装 `continuity-remote-cli`；状态主机的数据目录不是默认值时再加 `--remote-data-root`。这个模式只接受单个 `--project-id`。同一个项目只运行一个 relay，第二个会直接退出并指向 `service status`；不同项目的 relay 可以共用一台机器和一个数据目录。

单条消息是 `key=value` 行：project_id、task_id、job_id、status、model、failure_class、reason、error_excerpt（失败时 provider 的最后一条错误）、report_summary、next_tool、next_action 和 wake_event_id；在窗口（`--group-window-seconds`，默认 20 秒，设 `0` 关闭）内结束的多条同项目作业会合并为一条通知，每条作业占一行，共担同一 `cohort_id`。`next_action` 是主控接下来该调用的只读工具：完成或失败时 `continuity_worker_report`，进程丢失时 `continuity_worker_jobs`。投递是至少一次：relay 在投递成功后、回写前崩溃，会在退避后再投一次，日志和 `wake-failed`／`wake-delivered` 事件记录每次尝试；默认 30 次仍失败则记一条 `exhausted=true` 的 `wake-failed` 并停止重试（`--max-retry-attempts 0` 表示不放弃）。relay 不过滤内容，也不代替主控做任何决定。

### 执行者只是在等排队构建时不唤醒

执行者把构建交给别的机器后可以结束本轮，并在汇报里写 `WAIT_RC=<结果文件绝对路径>`，由项目自己的队列在文件生成后续跑。项目可以让这种结束不叫醒主控。默认关闭，未配置的项目行为不变。

```bash
continuity worker external-wait set --project-id demo --queue-file /srv/queue.txt \
  --pattern '^#wait-rc=(?P<files>\S+) demo {task_id} '
continuity worker external-wait show --project-id demo
continuity worker external-wait list --project-id demo   # 暂扣过的任务、结果文件、时间和结局
continuity worker external-wait off --project-id demo    # 关闭
```

`--queue-file` 是状态主机上的队列文件。`--pattern` 是表示“已登记”的行的正则，可重复。每条都必须含 `{task_id}` 和 `(?P<files>…)` 分组（逗号分隔的路径），汇报里的每个结果文件都要在其中；缺任一项时配置会被拒绝。队列把行改成不再列出结果文件的形式后，它不再算登记。

只有同时满足以下条件才暂扣唤醒：job 状态为 `completed` 且没有 `failure_class` 和 `reason`；汇报的第一段或最后一段里有以 `WAIT_RC` 开头的一行（代码块和引用里的不算），带以 `.rc` 结尾（或名为 `rc`）的绝对路径；主控没有这张卡的未读消息（来自该卡执行者的，或发给租约持有者、派发者的），暂扣期间新到的未读消息会立即放行；队列文件里有匹配行。队列通常在 job 结束后才登记，所以未匹配时先等 `--grace-seconds`（默认 420 秒）再唤醒；已登记的行消失后同样等这么久。从 job 结束起超过 `--max-wait-seconds`（默认 21600 秒）仍未续跑时照常唤醒。失败、超时、汇报或队列读不出、暂扣记录写不下时立即唤醒。补发的唤醒在 `reason` 里写 `wait-not-registered`、`wait-overdue`、`wait-unread-message` 或 `wait-check-failed`。

队列在结果文件生成后把登记行改写成不带文件列表的待执行行时，可以用 `--activated-pattern` 指出这种行（可重复，须以 `^` 开头并含 `{task_id}`），例如 `'^demo {task_id} '`。已暂扣的通知看到这种行后继续暂扣，最长 `--activation-grace-seconds`（默认 1800 秒，从首次看到起算，上限 3600），且不超过最长等待时间；到时仍未续跑则以 `wait-resume-stalled` 唤醒。不配置时行为不变。

另外，汇报里写的结果文件如果在本次执行开始前就都已存在，视为遗留标记，照常唤醒，`release_reason` 记为 `wait-results-already-there`（状态主机上看不到的文件不做此判断）。

暂扣不是丢弃：投递记录保持 `pending`，变更记录写 `controller.wake-held`（补发时写 `controller.wake-released`），`controller start` 与 `inbox` 的未确认列表把它标为 `held`。读取该任务的汇报不会取消超时唤醒；同卡发起新执行或关闭任务后，这条记录转为 `superseded`。

回退：`external-wait off` 后，下一轮投递会把暂扣中的通知全部发出。退回旧版本也一样，旧版本忽略新增字段，按普通待投递记录处理。常驻 relay 要重启才会加载新代码；`--remote` 模式在状态主机上认领，升级状态主机即可。

## 工作目录与存储清理

`storage` 登记执行者和子任务创建的工作目录、临时目录、证据目录和派发任务目录，在卡片结束后安全清理。默认只预览，加 `--apply` 才会删除。

```yaml
# storage-tiers.yaml：项目自己声明机器和存储层；Continuity 不内置任何路径
schema_version: context.storage-tiers/v1alpha1
machines:
  build-1:
    local_tiers: [hot]
tiers:
  hot:
    kind: filesystem
    declared_roots: [/srv/work]
```

```bash
continuity storage register --project-id demo --config storage-tiers.yaml --task-id task-a \
  --machine build-1 --tier hot --path /srv/work/task-a --kind workspace --class scratch
continuity storage report --project-id demo --config storage-tiers.yaml --orphans   # 用量、剩余空间、未登记目录与建议归属
continuity storage gc --project-id demo --config storage-tiers.yaml                 # 预览
continuity storage gc --project-id demo --config storage-tiers.yaml --apply
```

清理只处理已登记、位于声明根目录内、所属卡片已完成、合并、被替代或闲置的临时目录。Git 工作树用 `git worktree remove` 删除，分支保留；有未提交改动或未跟踪文件、正在 rebase/merge、被锁定，或独立克隆里有源仓库没有的提交时，一律跳过并在结果里说明原因。仓库里的子目录不删。派发任务目录只把已结束任务的 `output.jsonl` 截成末尾一段。`report` 显示每个存储层的已用、剩余和配额，超过 `capacity.high_watermark_fraction`（默认 0.85）时把最大的可清理目录排在前面；未登记目录只报告，并按卡片的 worktree 和分支给出建议归属。

运行 `continuity storage remote-gc --project-id demo --host build-1`，预览执行主机上有作业回执的关联工作树。`--host` 须与作业的 SSH 目标一致。默认保留作业结束未满 24 小时的工作树（可用 `--min-age-hours` 调整）。只有加 `--sizes` 才统计大小。确认后，持有有效租约的主控可加 `--apply` 逐个移除，保留分支。

如果适配器在执行主机的相同绝对路径创建镜像，但不记录 `execution_host`，请在 `--config` 指定的文件中设置 `project_id: demo` 和 `execution_hosts: {build-1: [adapter-a, adapter-b]}`。该映射默认为空。

任何项目的未关闭卡片或活动作业占用工作树、上级目录或子目录时保留该工作树，主目录及其上级除外。`--apply` 在锁内只把工作树改名移到旁边的 `.continuity-removing/`，放锁后复查再删除，新作业可立即在原路径重建。复查发现变化时移回原处；原路径已被占用则两处都留下，等人处理。中断的移除由下次 `--apply` 接着做；改名后登记没更新（包括新作业正等原路径时），也由它修复登记。

请用运行作业的账号清理。无法读取该账号进程的工作目录时，只有 `comm` 完全匹配 `systemd`、`(sd-pam)`、`sshd-session`、`fusermount3`、`sftp-server`、`ssh-agent` 或 `sshd` 的进程会被忽略并计入 `ignored_unreadable_own_processes`。名称不匹配或无法读取时，清理会保留工作树。其他账号中工作目录无法读取的进程只计入 `unreadable_other_processes`。

复查之后写进移走目录的内容会一起删除。

项目配置可用 `project_id: demo` 和 `retention.build_outputs: [dist]` 声明可清理的已忽略顶层构建目录。仅当设置 `automation.remote_gc_host: build-1` 时，不带 `--machine` 的 `storage gc` 才会一并检查该主机。默认关闭，不会创建定时任务。

## 远端、互斥与其他高级命令

```bash
continuity --remote state-host --remote-root /srv/project collaboration task list --project-id demo --format brief
```

SSH alias、项目 root 和执行者均需在所属机器显式配置。控制端 hook 可用 `bridge install` 转发；MCP 检索可在状态端运行，或选择精确 root 映射的 bridge_config。各 profile 独立配置，不复制原生账号、会话或配额数据；不暴露任意远端文件／进程管理。可恢复数据放持久盘，tmp 只放可重建内容。

| 命令族 | 作用与边界 |
|---|---|
| controller acquire/renew/status/host-capacity/run | `acquire --controller-token-file PATH` 从 PATH 读取租约令牌（16–128 个字母、数字、`_`、`.`、`-`），并始终打印当前 token；支持外层客户端族及跨项目 `--channel-limit`／`--model-limit` 容量门、状态汇总和串行集成；不阻止绕过工具的 Git。首次启用 guarded ledger v4 前须升级所有 dispatcher |
| controller wake-target/wake-relay | 执行者终态只写 `controller.wake-requested`；relay 用持久游标投递到登记的 T3 线程或命令，记 wake-delivered/wake-failed 并退避重试；`--remote` 在主控主机运行、经 SSH 读写状态主机；见[主控唤醒](#主控唤醒) |
| collaboration effect request/list/update | 记录外部操作请求、批准与回执；不等于已经执行推送／部署 |
| collaboration outbox-replay/repair-events | 补写元数据故障时保留的执行事实、检查旧游标问题；修复先检查、备份并按显式参数应用 |
| init/verify/attach，state/status/workspace | 项目 Profile、既有治理文件接入、State 与投影视图；高级 State 是可选层 |
| resume/inspect/autorun/checkpoint/work | 有 revision、claim、授权与验证门的 Work 接续和状态提交；不作为普通 Todo/MCP 的先决条件 |
| decision/constraint，export/import/rollback | 权威规划元数据与经过验证的 State 备份／回滚；State bundle 不覆盖整个外部协作数据根 |
| plan inspect，worktree-inventory，skills-audit，storage inspect | 有界计划路由、worktree／skill 审计和存储持久性检查；清理见[工作目录与存储清理](#工作目录与存储清理) |

### 账号池与额度导出

`continuity account list|show|pause|resume|pace` 管理 `worker configure --account` 声明的本地账号；相同供应商、执行主机和配置目录的适配器共用暂停状态。没有账号标签或配置目录的适配器继续按每模型隐式账号处理，以保持兼容。可用 `worker configure --account-home` 声明本机配置目录，该路径不会由 Web API 返回。`account pace ID --slack-percent N` 可配置窗口节奏门限，`quota report` 会报告资格和余量。暂停可带时区明确的 `--resets-at`，未给重置时间时须由操作员执行 `account resume`。账号信息不包含凭据。

`continuity quota export --format t3` 输出 T3 使用的 version-1 账号／窗口结构。只读看板端点 `/api/quota` 与 `/api/quota/t3` 返回账号状态及导出内容，不暴露配置目录或凭据；这些端点不会主动查询供应商额度。
