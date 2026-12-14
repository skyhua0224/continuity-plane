# 文档导航

[English](README.en.md) · [项目首页](../README.md)

## 按读者选择

| 你是谁／要做什么 | 阅读顺序 |
|---|---|
| 首次使用 | [使用说明](../USAGE.md) → [部署](deployment.md) → [按角色工作流](workflows.md) |
| 给 AI 接手／写任务简报 | [四条开工命令与简报约定](agent-start.md) |
| 各自本机 AI／CLI，共享私有 Issue／PR | [Gitea 协作后端](gitea-collaboration.md) → [仓库与全局配置](collaboration-storage.md) |
| 主控／执行方 | [派卡与收尾](workflows.md) → [命令与工具参考](commands.md) → [详细参数](field-workflows.md) |
| 换主控／接入记忆和交流习惯 | [主控连续性与分域记忆](controller-memory.md) |
| 远端或自定义 profile | [SSH 与 hook](deployment.md#控制端与状态端分离) |
| 想核对是否有效 | [现版本能力与验证](validation.md) → [历史实验方法](benchmarks.md) |
| 维护者发布版本 | [发布规范](releases.md) → [变更记录](../CHANGELOG.md) |
| 需要权威 State | [State 接入](state-workflows.md) → [架构](architecture.md) → [配置](configuration.md) → [API](api.md) |

## 专题

- [压缩接续与计量](lifecycle-parity.md)：宿主差异、采集范围与不可推导的结论。
- [类型化计划与交接](onboarding.md)：State 录入、消息和旧接入入口。
- [六种使用场景](use-cases.md)：问题与当前能力的边界。
- [MCP App 状态面板](mcp-app-status-panel.md)：在 T3 Code（内嵌）和 Antigravity（侧边栏／全宽）中实时查看只读状态。
- [项目投影](project-views.md)与[图形产品](visual-products.md)：可选能力与计划，不是默认安装条件。
- [历史实测](benchmarks.md)：保留原实验上下文，不当作最新版本效果承诺。

文档不保存动态任务进度、私有设备／项目／账号信息或原始会话。参数以当前 CLI help 为准；已知缺口在验证矩阵中显式列出。
