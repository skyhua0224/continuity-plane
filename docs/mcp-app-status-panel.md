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

页面默认显示所有项目；调用时传入 `project_id` 只显示一个项目。数据每 30 秒刷新一次，页面不可见时停止刷新。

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

- **T3 Code**：按 [部署文档](deployment.md) 接入 `continuity-mcp`，远端主机用 `continuity-mcp --proxy ssh://HOST`。页面显示在工具调用下方。对话停止后页面无法取新数据，会保留上次的内容并提示；在对话中发送一条消息，再选择 `刷新`。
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
