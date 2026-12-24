# 给人和 AI 的开工入口

[English](agent-start.en.md) · [安装与初始化](../USAGE.md) · [部署](deployment.md)

先确认当前任务、下一步和验证入口。可使用 CLI、SSH 或 MCP；已有任务卡与交接记录足够时，无需另行维护 Todo、重复 claim 或发送收件箱消息。

## 已注册项目：四条命令

存在 `.continuity/collaboration.toml` 且 backend 为 gitea-issues 时，先按 [Gitea 开工流程](gitea-collaboration.md) 检查版本、本机认证和 backend sync。身份来自 Gitea 用户账号；下方本地 agent assignee 不用于认领共享任务，也不要求固定主控。缺少版本时，仅在用户授权后安装；不要索取 Token。

主控交接或更换 Claude／Codex 主控时，先运行 `continuity controller start --project-id PROJECT --member LOCAL_MEMBER --format brief --max-output-bytes 4096`。它合并有界计划、下一步、报告／提问／工具 profile 和获批记忆；私人来源仍需本机授权，共享服务器只用 `--public-only`。详见[主控连续性](controller-memory.md)。

在项目目录执行，将 demo、agent-1、controller 替换为实际项目、独立执行者实例和主控。并发执行者不共用身份。

```bash
continuity --version
continuity whoami --root . --assignee agent-1 --controller controller
continuity collaboration packet --project-id demo --assignee agent-1
continuity handoff show --project-id demo
```

Alpha56 的 CLI 是 `0.1.0a56`，插件是 `0.1.0-alpha.56`。未注册的项目先走[初始化](../USAGE.md#初始化项目)，不覆盖已有 `.continuity/`。whoami 不登录 provider，也不授予主控租约。

## 简报模板

> 使用本项目的 Continuity 任务卡与共享交接记录。先核对项目、稳定执行者身份和分配给我的任务。已有 source-fresh、checkpoint-verified 恢复包时从中接续；否则只读有界 packet、handoff 及必要引用，不重读完整历史。不要领取他人的 queued 任务卡，不要使用强制 claim 或 force。符号检索先进行一次有界查询；无结果时再缩小搜索范围。实现前阅读适用的一手资料，记录版本、章节和采用理由；导入索引不代表已阅读。收尾时附上最终报告、commit、实际检查和未验证项；交接下一步、在途工作和待决事项。元数据状态不授权推送、部署或凭据操作。

不要求每个回复都宣告“用了工具”；只在事件变化、阻塞或需决策时提醒。无卡时按已约定的任务继续或请求分配，不凭工具猜任务。

## 按需展开

```bash
# 按当前任务选择，不要求逐项执行
continuity help task.update
continuity context lookup --root . --query YOUR_SYMBOL --format brief --max-output-bytes 1024
continuity rules export --project-id demo --audience worker --format text
continuity todo from-cards --project-id demo
```

替换符号名。规则使用完整导出和哈希附件；由任务卡生成的 Todo 仅是视图。来源索引可用 reference import-tsv/export-tsv 显式往返，冲突不自动覆盖；实际阅读或采用后再用 reference record 记录，不捏造证据。[角色工作流](workflows.md)包含派发和收尾示例。

MCP 用 continuity_help 查同名操作；continuity_plan 使用 action 与 parameters，例如：

```json
{"action":"task.list","project_id":"demo","format":"brief","parameters":{"assignee":"agent-1"}}
```

每次使用相同 executor_id，或在 server 环境配置 CONTINUITY_ASSIGNEE；connection/session ID 不作为执行者。MCP 未连接就用 CLI/SSH，普通计划元数据不要求 State claim。

## 安装验收

- 分别检查 CLI、插件缓存与新 MCP 握手。pip 升级不会自动刷新插件缓存；旧 tag 需按[部署步骤](deployment.md#codex-plugin-与-mcp)重设。
- 每个实际使用的 Claude profile 单独配置、验收 hook 和 MCP；不能只更新默认目录。
- 旧会话可能需要重连或新建。不要为升级终止在途执行者；配置存在不代表自然压缩事件已验证。
- 原生账号、会话和使用量在所属机器／profile 原地处理；只共享获准项目资料，不搬账号目录。

按[能力矩阵](validation.md)区分已验证与未知范围。
