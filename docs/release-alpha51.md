# Continuity Plane Alpha51 · 回复文本中输出网页看板链接

A small fix on top of Alpha50: the board link a controller gets after changing Continuity state now reaches the model, so replies can end with it.

Alpha50 之上的修复版本：主控变更 Continuity 状态后获得的网页看板链接现已输出至精简文本回复，便于主控在回复末尾附上。

### 🔗 看板链接 · The board link

- Alpha49 和 Alpha50 把 `board_link` 只放进了结构化数据，而 MCP 默认返回的是精简文本，模型看不到链接。现在精简文本的最后一行就是 `Board: <链接>`，附一句请主控在回复末尾带上它；只读查询、预览和执行者调用仍不附加该链接。
  Alpha49 and Alpha50 put `board_link` only in the structured result, while MCP replies are brief text by default, so the model never saw the link. The brief text now ends with a `Board: <link>` line asking the controller to end its reply with it; reads, previews and worker calls still carry none.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a51'
```

完整变更：[CHANGELOG](../CHANGELOG.md)
