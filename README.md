<div align="center">

# Continuity Plane

**为 AI 编程助手保存项目计划、任务分工和进度，支持跨会话接续与协作。**

[![PyPI](https://img.shields.io/pypi/v/continuity-plane?include_prereleases)](https://pypi.org/project/continuity-plane/) [![Release](https://img.shields.io/github/v/release/skyhua0224/continuity-plane?include_prereleases)](https://github.com/skyhua0224/continuity-plane/releases/latest) [![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE) [![由 Continuity Plane 管理](docs/assets/managed-with-continuity-plane.svg)](https://github.com/skyhua0224/continuity-plane)

简体中文 | [English](README.en.md)

</div>

---

## 这是什么

用 Claude Code、Codex 这类 AI 编程助手时，计划、分工和进度只存在于聊天记录里。聊天被压缩、关闭或交给另一个 AI 后，这些信息随之丢失：新会话只能重读代码推测进度，多个 AI 之间也互不了解分工。

Continuity 是一个本地运行的协作工具，为 AI 提供**独立于聊天的项目记录**：任务卡、负责人、进度、报告和待决事项。AI 可通过 MCP 工具读写这些记录。已安装并由宿主加载、信任的插件 hook 会在相应会话事件触发时保存或接续会话信息。

默认不需要外部数据库服务或常驻服务。运行 `continuity init` 会在项目内创建项目状态（State）SQLite 文件 `.continuity/state.sqlite3`。

主控记忆是经审核后在会话开始时注入的参考笔记，与项目状态（State）的追加式、带修订号事件审计日志分开保存。记忆笔记不具有 State 级审计记录。

## 适用场景

| 场景 | 不用 Continuity | 用 Continuity |
|---|---|---|
| 上下文压缩了，或者第二天新开会话 | 计划留在旧对话里，AI 重读代码猜进度 | 可从项目记录读取当前任务、下一步、约束和待决事项；启用宿主 hook 后可在相应事件中接续会话 |
| 一个 AI 当主控，把任务交给多个 AI | 你手动写提示词、监控进程、从日志里找报告 | 主控把任务拆成任务卡并派发；完成情况可通过事件记录或已配置的会话投递路径获知，报告保存在卡片上 |
| 让 AI 在后台并行跑子任务 | Claude Code 原生后台子代理每 30 秒用自己的模型重读整段记录，只为生成一行状态文字 | Continuity 派发的执行者是独立进程，没有这笔额外开销 |
| 换人或换模型接手 | 从头讲一遍 | 交接记录保留计划、分工和待决事项 |

## 📊 实测：用与不用

以下结果来自 Claude Code 会话（Sonnet 5.5），在隔离目录中运行，提示中未提及 Continuity。原评测脚本不包含在公开发行版中，因此无法仅凭发行版复现这些结果。

**接手昨天的工作**（前一个会话已不可用，新会话要说出：每件事的状态、谁负责、待决事项；共 5 项，每组 3 次）

| | 答对几项（3 次） | token（中位数） |
|---|---|---:|
| 只有代码和 git 记录 | 1、1、1 | 77,640 |
| 有一份开工时手写的 PLAN.md | 2、4、1 | 78,531 |
| **用 Continuity** | **4、4、5** | **64,333** |

**后台并行跑子任务**（Claude Code 2.1.312，一个子任务运行约 2.5 分钟）

| | 额外的“进度摘要”模型调用 |
|---|---:|
| 原生后台子代理 | 5 次（每 30 秒一次，每次带上子代理的完整记录） |
| **Continuity 派发的执行者** | **0 次** |

**上下文压缩之后**：恢复信息约 1.1 KB，当前任务、下一步、约束、待决事项、验证入口 5 项全部正确（模拟会话，3 次）。

**检索的适用范围**：在一个 807 个文件的 C++ 仓库里查找 3 个类型的定义时，Claude 自带的 grep 一次即找到全部定义，用了 37k token；Continuity 的代码检索也找到全部定义，但因加载工具和查询增加了轮次，用了 85k token。对单个名称的定义进行检索时，grep 更合适；Continuity 检索适用于 grep 结果过多，或需要查找大型仓库中符号引用位置的情况。

版本之间的改进数据在各版本的 [版本说明](docs/releases.md)里。

## ✨ 核心特性

- **任务卡与待办** — 把“先修 A、再测 B、最后写说明”拆成任务卡，分给不同的 AI 或人；每张卡写明目标、允许改的文件和验收条件，待办清单由任务卡生成
- **派发与监督 AI 执行者** — 一个工具调用把卡片交给 Codex、Claude 或 Antigravity CLI 后台执行；Continuity 记录启动、心跳、退出原因、运行环境和最终报告，报告自动挂回卡片，执行者的提交自动取回项目仓库；并发按渠道、额度按账号管理
- **跟踪执行结果** — 执行者的启动、进度和结束事件写入持久记录；主控可通过事件读取结果。会话投递需配置投递目标并运行 relay，见[所有者通知通道](docs/commands.md#所有者通知通道)。可选的 Telegram 面板支持查看状态、回答问题和接收提醒，也可转发至已配置的通知通道
- **压缩和换会话时接续工作** — 已安装并由宿主加载、信任的插件 hook 在对应会话事件触发时保存或接续会话信息；更换主控时，交接记录可保留计划、待决事项和批准来源
- **缩小代码检索范围** — 本地代码索引按符号、路径或反向依赖返回少量位置，默认约 1 KB；简单按名称查找定义时，grep 通常更合适
- **共享规则和资料** — 规则、术语、参考文档、经验分开记录，派发上下文可附上相关规则；MCP 服务器提供工具说明，并为常用操作提供独立的类型化工具
- **用量看得见** — `continuity observe adoption` 统计每个 AI 会话通过 MCP 和 CLI 使用 Continuity 的次数，可据此看出哪些操作仍通过 shell 执行

<details>
<summary><strong>任务卡、待办与交接</strong></summary>

- 卡片字段：标题、正文、目标、下一步、验收条件、负责人、泳道、优先级、允许修改的文件、worktree、分支、提交、验证记录和最终报告
- 状态：queued、dispatched、active、blocked、ready-for-review、completed、merged，以及 rejected、superseded
- 依赖：`--dependency` 声明前置卡片，`task list --dependencies-ready` 只列可以开工的卡
- 待办：`todo from-cards` 按负责人把卡片投影成清单；也可以把一段多事项指令编译成个人待办
- 交接：`handoff write` 保存当前计划、下一步和待决事项；`handoff show` 优先展示待决事项、阻塞任务卡和失败作业。经审核并在会话开始时注入的主控记忆是参考笔记，不属于项目状态（State）的追加式、带修订号事件审计日志
- 共享后端：可选私有 Gitea Issue／PR 作为任务来源，各成员用本机 CLI 和 MCP 访问

</details>

<details>
<summary><strong>执行者派发、队列与额度</strong></summary>

- 执行者配置：Codex、Claude Code 或任意自定义命令；Continuity 不保存也不复制登录信息
- 派发前预览：组装好的提示词、规则、代码路标和检查结果，确认后再启动
- 后台监督：心跳、无输出时长、超时、退出码、实际工作目录和 Git HEAD；崩溃或重启后可列出并清理遗留记录
- 队列：容量或额度不够时排队，单实例 runner 依次启动；临时 429／额度错误自动退避重试
- 回退策略：项目级 fallback 只在同一模型的临时重试用完后启用；认证失败和内容策略拒绝不会自动换渠道
- 续跑：运行 `worker resume` 可继续原生会话；模型额度恢复后优先回到原线程

</details>

<details>
<summary><strong>Hooks 与 MCP</strong></summary>

- Hooks：`SessionStart`、`PreCompact`、`PostCompact`、`UserPromptSubmit`、`PostToolUse`、`Stop`、`SessionEnd`；Claude Code 另有 `SubagentStart`／`SubagentStop`，Codex 另有 `PreToolUse`
- MCP：`continuity` 服务器提供任务、派发、等待、报告、交接和代码检索工具
- 远程：控制端和状态端可以分在两台机器，通过 SSH 转发 hooks 和命令
- 计量：区分实际返回字节、hook 注入、宿主 token 和缓存计数；采用率统计只记次数，不存会话内容

</details>

## 🧭 工作方式

```mermaid
flowchart LR
    U[你] -->|一段需求| C[主控 AI]
    C -->|continuity_task_add| K[(任务卡)]
    C -->|continuity_worker_dispatch| W1[执行者 A]
    C -->|continuity_worker_dispatch| W2[执行者 B]
    W1 -->|continuity_report_final| K
    W2 -->|continuity_report_final| K
    K -->|结束通知 + 下一步工具| C
    C -->|continuity_handoff_write| H[(交接记录)]
    H -->|宿主 hook 启用并触发后接续| C
```

一个典型的过程：

1. 你给主控一段需求。主控用 `continuity_task_add` 拆成几张卡，写明每张卡的目标和验收方式。
2. `continuity_worker_dispatch` 先预览，再 `launch=true` 交给执行者后台运行。
3. 主控调用 `continuity_events_wait` 等待并读取事件。若需向会话投递结束消息，还需配置投递目标并运行 relay。
4. 执行者完成工作后，调用 `continuity_report_final`：报告、提交和检查结果写回卡片，卡片标为待评审，并通知主控。
5. 主控读报告、安排评审或合入。上下文接近上限时运行 `continuity_handoff_write`；已启用的宿主 hook 可在后续会话按宿主合同接续工作。

## 🚀 快速开始

需要 Python 3.11+ 和 Git。

```bash
pipx install 'continuity-plane==0.1.0a56'
continuity --version
cd your-repo
continuity collaboration register --project-id demo --control-root . --repository-root .
```

然后在 AI 助手里安装插件（见下一节），再提交需求，例如“把这三项工作分给两个助手，并记录交接要求”。你也可以先手动创建任务卡：

```bash
continuity collaboration task add --project-id demo --task-id first-card --lane-id main --mode patch --priority p1 --title '创建示例任务卡' --objective '验证任务卡流程' --next-action '查看任务卡' --exit-criterion '任务卡出现在列表中' --body '记录待执行事项'
continuity collaboration task list --project-id demo --format brief
```

已有环境、venv、Windows 路径、升级和回滚见[部署说明](docs/deployment.md)。

## 🤖 接入 AI 助手

| 宿主 | 安装 | 获得的能力 |
|---|---|---|
| Claude Code | `continuity-plane` 插件 | 协作 skill、全部 hooks、`continuity` MCP 服务器 |
| Codex | Codex plugin `continuity-plane-state` | 任务、派发、等待、报告、代码检索等 MCP 工具和协作 skill |
| Codex | Codex plugin `continuity-plane-search` | 只有代码检索一个 MCP 工具；已装 `continuity-plane-state` 时不需要 |
| Codex | Codex plugin `continuity-plane` | 会话与压缩 hooks |
| Antigravity CLI | `continuity agy install` 安装的 `continuity-plane` 插件 | 协作 skill、生命周期 hooks、`continuity` MCP 服务器 |
| 其他 stdio MCP 客户端 | 手动添加 `continuity-mcp` | 同样的 MCP 工具 |

```bash
claude plugin marketplace add skyhua0224/continuity-plane
claude plugin install continuity-plane@continuity-plane --scope user
codex plugin marketplace add skyhua0224/continuity-plane --ref v0.1.0-alpha.56
codex plugin add continuity-plane-state@continuity-plane
codex plugin add continuity-plane@continuity-plane
continuity agy install --scope global
```

升级后需要重连 MCP 或新开会话，宿主才会加载新工具。Codex 安装插件后要在 `/hooks` 里信任新的 hook 定义。

最常用的 MCP 工具：

| 什么时候 | 工具 |
|---|---|
| 会话开始、压缩之后、收到任务 | `continuity_start` |
| 拆分、修改、查看任务 | `continuity_task_add` · `continuity_task_update` · `continuity_task_list` · `continuity_task_show` |
| 派给执行者并等待 | `continuity_worker_dispatch` → `continuity_events_wait` → `continuity_worker_report` |
| 执行者汇报 | `continuity_progress` · `continuity_report_final` · `continuity_review_request` |
| 交接 | `continuity_handoff_write` · `continuity_handoff_show` |
| 找代码 | `continuity_context_lookup` |
| 其他操作（规则、资料、额度、队列、批次） | `continuity_plan(action=…)`，参数用 `continuity_help` 查 |

完整的命令、参数和 hooks 说明见[命令与工具参考](docs/commands.md)。

## 📚 文档

| 任务 | 文档 |
|---|---|
| 安装、升级、插件、多台机器 | [部署说明](docs/deployment.md) |
| 一个人用、主控带执行者、团队协作 | [使用说明](USAGE.md) · [按角色的工作流](docs/workflows.md) |
| 给 AI 的开工与收尾约定 | [开工指南](docs/agent-start.md) |
| 所有命令、参数、hooks | [命令与工具参考](docs/commands.md) |
| 换主控时恢复计划和习惯 | [主控连续性](docs/controller-memory.md) |
| 典型使用场景 | [使用场景](docs/use-cases.md) |
| 项目视图与图形界面的进度 | [项目视图](docs/project-views.md) · [图形产品](docs/visual-products.md) |
| 已验证的能力和已知限制 | [验证矩阵](docs/validation.md) |
| 版本变化 | [变更记录](CHANGELOG.md) · [Releases](https://github.com/skyhua0224/continuity-plane/releases) |

## ⚠️ 已知限制

- 任务卡记录的是意图和事实，不授予合并、推送、部署、付费模型或账号权限。
- `allowed-file` 和仓库写保护用来防止误操作，不是安全沙箱。
- 只有通过 Continuity 派发的执行者才有完整的运行记录；宿主自己的子代理只记录开始和结束。
- 事件保存在持久记录中，可通过事件读取路径获取。会话投递需要配置目标并运行 relay；未配置时不会向会话投递。
- Windows 原生 CLI 与 hook 入口已在 Windows 11 验证，Windows 上的 Claude Code 会话、真实多账号额度和双机长时间等待还缺少现场验证，见[验证矩阵](docs/validation.md)。

## 🐛 反馈

提交 [Issue](https://github.com/skyhua0224/continuity-plane/issues) 时请附上：`continuity --version`、宿主（Claude Code／Codex 及版本）、脱敏后的命令和输出、复现步骤。不要上传原始会话、密钥或私有项目资料。

## 📄 许可证

[Apache-2.0](LICENSE)，归属要求见 [NOTICE](NOTICE)。
