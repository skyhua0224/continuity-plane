# 对话里的状态页

[English](mcp-app-status-panel.en.md) · [文档导航](README.md)

在支持 [MCP Apps（SEP-1865）](https://github.com/modelcontextprotocol/ext-apps) 的客户端中，请助手调用 `continuity_status_panel`，即可在对话中打开所有者面板，查看待决定的所有者问题、任务进展和额度。

## 页面内容

1. **等你决定**：助手提出且尚未回答的所有者问题，临近过期的排在前面。问题可附带图片，选择缩略图可查看大图；选项绑定图片时，可选择对应图片，也可输入自定义答案。
2. **可能卡住**：找不到进程超过 2 分钟，或 60 分钟没有新输出的任务。正在等待额度恢复的任务不算卡住。没有这类任务时，这一栏不显示。
3. **正在进行**：按项目分组，每项任务显示执行者最近记录的一句说明。展开任务可查看最近步骤。
4. **今天完成**：按你所在的时区计算，不含评审和调研任务。
5. **额度**：每个账号一行，显示最紧张的窗口和重置时间。读不到时写明原因，过期的读数不显示。

排队和待评审的数量、事件记录、单项任务的完整时间线在网页看板里。`continuity web` 运行时，页面会给出看板链接。

页面默认显示所有项目；调用时传入 `project_id` 只显示一个项目。数据每 30 秒刷新一次，页面不可见时停止刷新。页面优先通过 MCP Apps host bridge 读取；桥接在对话轮次间关闭后，若已配置可由 T3 访问的看板，会改用短期、只读、项目限定的 HTTP 凭证继续刷新。刷新失败会显示一条原因提示，并保留已有静态内容。MCP Apps CSP 按 SEP-1865 声明 `connectDomains`，由宿主据此生成 `connect-src` 策略；参考 [SEP-1865 Apps UI resource metadata](https://github.com/modelcontextprotocol/ext-apps/blob/main/specification/draft/apps.mdx#csp)。

HTTP/LAN 看板地址不能作为 HTTPS iframe 的可靠回退：浏览器可能按混合内容规则阻止请求。默认只允许受信任的 HTTPS 来源和 HTTPS 看板地址。所有者决定进行 HTTP 实测时，可在看板 web 服务和提供 MCP Apps 工具的 MCP server 进程环境中都设置 `CONTINUITY_PANEL_HTTP_TRIAL=1`，并把 `CONTINUITY_PANEL_ALLOWED_ORIGIN` 设为 T3 面板的精确来源（例如 `http://panel.example:8765`）；看板 `public_url` 也须为 T3 可达的 HTTP 地址。systemd user 服务可用 `systemctl --user edit continuity-web.service` 加入 `[Service]` 下的 `Environment=CONTINUITY_PANEL_HTTP_TRIAL=1` 和 `Environment=CONTINUITY_PANEL_ALLOWED_ORIGIN=http://panel.example:8765`，然后执行 `systemctl --user daemon-reload` 和 `systemctl --user restart continuity-web.service`。在 MCP server 的启动环境中设置相同变量并重连 MCP。关闭试用时，从两个进程环境删除 `CONTINUITY_PANEL_HTTP_TRIAL`（或设为 `0`），并重启服务、重连 MCP；HTTPS 默认行为不变。`CONTINUITY_PANEL_ALLOWED_ORIGIN=null` 仅在试用期开启时允许沙盒 iframe 的 opaque origin：任何持有有效短期项目限定只读 token 的 opaque-origin 页面都可能读取该项目面板，风险由 token 的短时效和只读范围缓解，但不消除；绝不配置通配 CORS。浏览器仍可能阻止 HTTPS iframe 对 HTTP 的混合内容请求，因此这是约 10 分钟的连通性试验，不是安全或可达性保证。当前没有替用户验证特定 T3 部署的跨网可达性。

## 回答问题

选择选项、图片或提交自定义答案后，客户端会弹出确认框，列出问题和答案。确认后答案才会提交，并发给提问的助手。只有第一次回答有效；提交时问题已在别处回答或已经过期，页面会说明，不会覆盖原来的答案。

提问时附图：

```bash
continuity notify ask --project demo --asker my-agent --question '用哪种画法？' \
  --option '曲线' --option '柱状' \
  --image 'curve.png=曲线=曲线' --image 'bars.png=柱状=柱状'
```

`--image` 的格式是 `路径=说明[=选项]`，最多 16 张，每张不超过 8 MiB；路径以存放 Continuity 数据的主机为准。图片会复制到 Continuity 的数据目录，原文件可以删除。`--supersedes 问题编号` 用新问题替换旧问题。MCP 工具 `continuity_ask_owner` 有同名参数。

## 在哪里打开

- **T3 Code**：按 [部署文档](deployment.md) 接入 `continuity-mcp`，远端主机用 `continuity-mcp --proxy ssh://HOST`。页面显示在工具调用下方。若桥接已关闭，页面使用已配置的可达 HTTPS 看板回退；若桥接和回退都不可用，会保留上次内容并提示。
- **Antigravity**：启用 `continuity-plane` 插件后，从侧边栏的 `+` 菜单或左侧导航打开 **Continuity**，也可以在对话中调用工具。
- **其他客户端**：不支持 MCP Apps 时，工具返回摘要及最多 3000 bytes 的开放问题文字视图。

## 额度来源

Continuity 自身记录的读数会默认显示。其他来源可在数据目录的 `owner-panel-settings.json` 中配置：

```json
{
  "project_names": {"demo": "演示项目"},
  "quota_labels": {"model-a": "主账号", "model-b": null},
  "quota_sources": [
    {
      "label": "按量付费",
      "command": ["/path/to/spend", "--today"],
      "windows": [{"name": "today", "used": "spent ([0-9.]+)", "limit": 30, "unit": "CNY"}]
    }
  ]
}
```

- `project_names`：页面上显示的项目名称，默认用项目编号。
- `quota_labels`：把模型或账号对应到一行的名称，`null` 表示不显示。
- `quota_sources`：用 `command` 运行命令，或用 `file` 读取文件。输出是 JSON 时，`used`、`resets` 和 `observed` 写字段路径，例如 `report.weekly.percent`；输出是文字时，`used` 写带一个分组的正则表达式。设置 `limit` 后，`used` 按用量换算成百分比。命令最多每 5 分钟运行一次，45 秒超时。

命令以你的账号权限运行，只填写你信任的程序。

## 数据与权限

- 页面数据不进入模型的上下文，模型只得到摘要。
- `continuity_panel_data`（只读）和 `continuity_panel_answer`（需要确认）只供页面使用，只提供给不会把它们交给模型的客户端；执行者会话无法获取这些工具。确认框由客户端显示，Continuity 无法核实它是否弹出，所以请只在你信任的客户端里使用。
- 页面是一个不超过 64 KB 的 HTML 文件，不加载外部资源，跟随客户端的浅色或深色主题。内容以中文为主时，界面用中文，否则跟随客户端的语言。
- 后台由一个短时进程汇总各项目的记录，写入数据目录的 `owner-panel.json`，所有对话共用。

## 聊天里的交互式回答

主控可用 `continuity_present_answer_ui` 在聊天里显示表格、图表、对比和表单，由模型用受限的 JSX 写出。所有者可以直接回答问题、修改任务卡，或让主控开始下一轮；没有其他动作。

- 每个按钮旁写明将执行的动作、目标和写入的值。点击后立即执行，不再二次确认；Continuity 只记录点击来自哪个宿主，不验证点击者身份。
- 页面 24 小时后失效，同一个按钮只执行一次。
- 模型写的内容不会作为代码运行，页面也不能访问网络。
- 宿主须支持 MCP Apps；不支持时显示文字。
