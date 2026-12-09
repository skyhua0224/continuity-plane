# Continuity Plane Alpha51 · 看板链接真正出现在回复里

A small fix on top of Alpha50: the board link a controller gets after changing Continuity state now reaches the model, so replies can end with it.

Alpha50 之上的小修复：主控改变 Continuity 状态后拿到的看板链接，现在真正送到模型手里，回复末尾能带上它。

### 🔗 看板链接 · The board link

- Alpha49 和 Alpha50 把 `board_link` 只放进了结构化数据，而 MCP 默认返回的是精简文本，模型看不到链接。现在精简文本的最后一行就是 `Board: <链接>`，附一句请主控在回复末尾带上它；只读查询、预览和 worker 的调用仍然不带。
  Alpha49 and Alpha50 put `board_link` only in the structured result, while MCP replies are brief text by default, so the model never saw the link. The brief text now ends with a `Board: <link>` line asking the controller to end its reply with it; reads, previews and worker calls still carry none.

### 升级 · Upgrade

```bash
pipx install --force 'continuity-plane==0.1.0a51'
```

完整变更：[CHANGELOG](../CHANGELOG.md)
