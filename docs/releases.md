# 发布、版本与说明约定

[English](releases.en.md) · [变更记录](../CHANGELOG.md) · [部署与升级](deployment.md)

## Release 分类与 alpha 版本号

GitHub 上已发布的版本统一使用普通 **Release**，当前版本为 Alpha56。包版本为 `0.1.0a56`，tag 为 `v0.1.0-alpha.56`；发布时标为 Latest。这不把代码宣称为生产稳定版，也不改变 PyPI 的预发行排序规则。

升级使用明确版本约束，或在 pipx/pip 中显式允许 `--pre`。旧 tag、commit、发行资产与包内容不因分类／标题整理而重写。历史 Release 只修正分类和面向用户的说明，原发布年代与兼容范围保留。

## 标题

格式：`Continuity Plane Alpha N · 用户可感知的主题`。近期版本：

| 版本 | 主题 | 说明 |
|---|---|---|
| Alpha56 | 主控记得住决定，聊天里可直接点选 | [版本说明](release-alpha56.md) |
| Alpha55 | 执行故障更清晰，所有者问题送达更可靠 | [版本说明](release-alpha55.md) |
| Alpha54 | 网页控制台默认入口与终端配对 | [版本说明](release-alpha54.md) |
| Alpha53 | 网页控制台：查看进度、回答问题与补充要求 | [版本说明](release-alpha53.md) |
| Alpha52 | 派发、接续与测试可见性增强 | [版本说明](release-alpha52.md) |
| Alpha51 | 回复文本中输出网页看板链接 | [版本说明](release-alpha51.md) |
| Alpha50 | 提交身份仅重写本次作业新建的提交 | [版本说明](release-alpha50.md) |
| Alpha49 | 实时网页看板、作业巡检与提交身份管理 | [版本说明](release-alpha49.md) |
| Alpha48 | 一步派发、失败诊断与限流后自动续跑 | [版本说明](release-alpha48.md) |
| Alpha47 | 交付前检查与按任务过滤规则 | [版本说明](release-alpha47.md) |
| Alpha46 | 按项目隔离唤醒中继与真实链路测试 | [版本说明](release-alpha46.md) |
| Alpha45 | 按项目划分话题且唤醒不补发历史事件 | [版本说明](release-alpha45.md) |
| Alpha44 | 任务卡清理、目标里程碑视图与原地升级 | [版本说明](release-alpha44.md) |
| Alpha43 | 集成基线验证门禁与派发方核验 | [版本说明](release-alpha43.md) |
| Alpha42 | 单命令配置主控唤醒与事件游标保护 | [版本说明](release-alpha42.md) |
| Alpha41 | 作业结束后触发主控唤醒与按渠道账号调度 | [版本说明](release-alpha41.md) |
| Alpha40 | 新增 Antigravity CLI 执行者 | [版本说明](release-alpha40.md) |
| Alpha39 | 移动端进度视图与按任务卡清理工作区 | [版本说明](release-alpha39.md) |
| Alpha38 | 移动端进度管理与原生 Windows 支持 | [版本说明](release-alpha38.md) |
| Alpha37 | 跨模型接续与派发队列运行 | [版本说明](release-alpha37.md) |
| Alpha36 | Agent 主动使用与 token 消耗优化 | [版本说明](release-alpha36.md) |
| Alpha35 | 可观察派发与可恢复等待 | [版本说明](release-alpha35.md) |
| Alpha34 | HTTP 拦截与模型内容拒绝分流 | [版本说明](release-alpha34.md) |
| Alpha33 | 派发热路径与历史规模解耦 | [版本说明](release-alpha33.md) |
| Alpha32 | 主机恢复、依赖与可解释调度 | [版本说明](release-alpha32.md) |
| Alpha31 | 可靠 inbox 契约与结构化 MCP 错误 | [版本说明](release-alpha31.md) |
| Alpha30 | 可靠派发队列与可行动交接 | [版本说明](release-alpha30.md) |
| Alpha29 | 主控连续性与分域记忆 | [版本说明](release-alpha29.md) |
| Alpha28 | 兼容现有 Gitea 登录名称 | [版本说明](release-alpha28.md) |
| Alpha27 | 私有 Issue／PR 协作与可靠接手 | [版本说明](release-alpha27.md) |
| Alpha26 | 协作体验改进与可靠报告 | [版本说明](release-alpha26.md) |
| Alpha25 | 主控交接与可靠派发 | [版本说明](release-alpha25.md) |
| Alpha24 | 执行者闭环与规则交付 | [版本说明](release-alpha24.md) |
| Alpha23 | 双端接续与执行建议 | [版本说明](release-alpha23.md) |
| Alpha22 | 有界检索与协作视图 | [版本说明](release-alpha22.md) |
| Alpha21 | 计划录入与消息交接 | [版本说明](release-alpha21.md) |

标题不放设备、私有项目或内部任务编号；不堆砌 commit 名或夸大“全面最优”。

## 版本说明模板

从 Alpha36 起，版本说明按下面的格式写。读者是准备升级的用户：先让你知道这一版解决了什么，再告诉你接下来要做什么。

````markdown
# Continuity Plane Alpha N · 一句话主题

一段话：这一版主要解决什么问题，谁最受益。

> **升级后请重连 MCP 或新开会话。**（以及其他必须知道的事，加粗，放最前）

### 🤖 主题一（如“Agent 主动使用”）

- 新增 X：做什么的时候，现在可以怎样。
  Added X: when you …, you can now ….
- X 现在会 Y（以前 Z）。
  X now does Y (it used to Z).
- 修复 在什么情况下 出现什么问题。
  Fixed … when ….

### 🧰 主题二 …

### 📊 实测

环境、数据规模、方法（工具、次数）、中位数和 p95；有对照组时写清对照。复现命令或脚本路径。

### ⚠️ 已知限制

- 每条一句。

### 升级

```bash
pipx install --force 'continuity-plane==0.1.0aN'
```

完整变更：CHANGELOG 链接 · 文档链接
````

规则：

- 每条更新中文一句、英文一句，事实一致；主题用 emoji 小标题分组。
- 写用户能感知的行为。内部文件名、类名、实现路径放到 CHANGELOG 或提交记录。
- 实测只放本版本新测的数据；旧实验写明版本和日期，放 [历史实验](benchmarks.md)。

中英文说明保持相同事实；安装和限制不得只出现在一种语言。最新文档链接指向 main；历史 tag 中没有的新文档不得伪造 tag 链接。

## 维护者发布检查

- 测试与构建绑定同一源码；公开导出通过隐私、链接、命令和打包检查。
- 核对 CLI、MCP、插件版本与安装入口；安装不等于原生 hook 已触发。
- 通过普通 commit/tag 发布，不 force 移动 tag；保留失败证据，不覆写已经发布的 PyPI 包。
- 创建新 GitHub Release 不加 prerelease 标记；将该新版本显式设为 Latest。
- 用已有 OIDC Trusted Publisher 发布；不把账号密钥写入源码或版本说明。
- 分类／说明修订只 PATCH 现有 Release，不删除重建或重新上传资产；保留修改前元数据，并核对 ID、tag、published_at、资产 ID／摘要未变。
- 观察 workflow 结果。旧版本已存在时不通过重复上传“修复”分类；如触发重复发布，应确认是已存在同版本，不覆盖包。
- 安装说明、回滚和已知限制先更新，再宣称版本可采用。无真实数据时不造节省率或成本。

API 与事件参考：[GitHub Releases API](https://docs.github.com/en/rest/releases/releases#update-a-release)、[Release workflow events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#release)。
