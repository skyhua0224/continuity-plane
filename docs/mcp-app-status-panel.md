# MCP App 状态面板

[English](mcp-app-status-panel.en.md) · [文档导航](README.md)

在支持 [MCP Apps（SEP-1865）](https://github.com/modelcontextprotocol/ext-apps) 的客户端里，不用离开对话就能直接看 Continuity 的实时运行状态。

面板是严格只读的，通过 `continuity_status_panel` 工具和内嵌的 `ui://continuity/status-panel.html` 资源提供，每 15 秒自动通过只读工具轮询刷新，不发起任何外部网络请求。

## 面板里能看到什么

面板分两层，收起时只占一行，展开后分四个标签页：

1. **一行状态栏（顶层）** — 显示当前项目（多项目时可直接切换）、运行中数量、排队数、停滞数、待审查数、阻塞数和额度告警数。点击任意数字徽标会直接展开并跳到对应标签页；如果 `continuity web` 正在运行，右侧会出现直达看板的 `Board ↗` 链接。
2. **Jobs（运行中的任务）** — 列出活跃和最近的执行任务：卡片链接、负责人、模型、存活状态（`alive`、`waiting`、`stalled`、`gone`、`remote`）以及静默时长（每秒本地跳动，超过 5 分钟自动高亮）。
3. **Attention（需要关注的卡片）** — 分组列出阻塞卡片（带阻塞原因）和待审查卡片（`ready-for-review`），点击卡片编号可直达 Web 看板详情页。
4. **Quota（额度与冷却）** — 按模型和账号展示剩余额度进度条、重置倒计时，以及被限流或额度耗尽而暂停的账号冷却提示。没有官方订阅计数器的接口会明确显示 `unknown`。
5. **Events（最近 20 条事件）** — 按时间倒序展示项目最近 20 条变更记录，包括进度更新、任务停滞、卡片状态变化和额度变动。

## 在 T3 Code 中查看

T3 Code 原生支持 MCP Apps，会在工具调用下方直接内嵌渲染面板：

1. 按 [部署文档](deployment.md) 把 `continuity` MCP 服务接入 T3 Code（本机直接运行 `continuity-mcp`，远端可用 `continuity-mcp --proxy ssh://HOST`）。
2. 在对话里让助手调用 `continuity_status_panel`（可省略 `project_id`，默认取当前工作区项目；也可以指定 `project_id`）。
3. 面板会在该工具调用下方以内嵌卡片展示。因为 `continuity_status_panel` 声明了只读属性，后续 15 秒自动轮询刷新不需要每次确认。

## 在 Antigravity 中查看

Antigravity 支持将同一个工具打开在侧边栏（`aux_pane`）和左侧导航全宽视图（`global`），无需先发消息：

1. 安装或确认 `continuity-plane` 插件已启用（可用 `continuity doctor --agy --root .` 检查，详见 [部署文档](deployment.md#antigravity-cli-插件)）。
2. 打开方式有三种：
   - **侧边栏标签页（`aux_pane`）**：点击对话右侧面板的 `+` 菜单，选择 **Continuity**；或在对话中调用 `continuity_status_panel`，面板会固定在对话旁随项目变化自动刷新。
   - **全宽视图（`global`）**：从左侧导航栏选择 **Continuity**，全宽查看多项目状态。
   - **对话内调用**：直接调用 `continuity_status_panel(project_id="...")` 查看指定项目。

如果客户端从 `+` 菜单或侧边栏以空参数 `{}` 打开面板，服务端会自动选中当前工作区项目或最近活跃的项目；页面顶部仍可随时切换到其他已注册项目。

## 看板深链接

如果本机或状态主机已经启动了 `continuity web`（或通过 `continuity web service install` 常驻），面板会自动读取 `web_server_info.current_url()`，把顶部 `Board ↗` 和每张卡片编号变成可点击深链接；看板未运行时自动隐藏链接，不显示失效地址。

```bash
continuity web --open
```

## 注意与限制

- 本面板严格只读，不提供派发、停止、改状态或审批等写操作。
- 全部 CSS 与 JS 内联在单个 HTML 资源中（约 50 KB），不加载外部 CDN 或字体，遵循浅色／深色主题并安全折行中英文文本。
- 在不支持 MCP Apps 的纯文本客户端中，调用 `continuity_status_panel` 会退化为一段简短的纯文本状态摘要，不影响正常使用。
