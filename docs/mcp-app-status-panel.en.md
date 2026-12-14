# MCP App Status Panel

[中文](mcp-app-status-panel.md) · [Documentation map](README.en.md)

Check Continuity's live status right inside any [MCP Apps (SEP-1865)](https://github.com/modelcontextprotocol/ext-apps) host without switching windows.

The panel is strictly read-only. It is served by the `continuity_status_panel` tool and the bundled `ui://continuity/status-panel.html` resource (`text/html;profile=mcp-app`), polls the read-only tool every 15 seconds, and makes zero external network fetches.

## What the panel shows

The layout uses two levels — a compact one-line bar that expands into four tabs:

1. **One-line status row** — Shows the active project (with a switcher when multiple projects are registered) plus counts for running jobs, queued cards, stalled jobs, cards needing review, blocked cards, and quota warnings. Clicking any metric chip expands directly to the matching tab; when `continuity web` is running, a `Board ↗` button opens the full web board.
2. **Jobs** — Active and recent runs with card link, assignee, model, liveness badge (`alive`, `waiting`, `stalled`, `gone`, `remote`), and silent duration (live-ticking every second and highlighted once silent for 5+ minutes).
3. **Attention** — Cards waiting for action, grouped into **Blocked** (with the recorded blocked reason) and **Ready for review**, each linked to its web board card page when available.
4. **Quota** — Per-model remaining quota bar and reset countdown alongside paused-account cooldown banners. Models without an official subscription counter show `unknown` rather than zero usage.
5. **Events** — The latest 20 project events in reverse chronological order (progress notes, stall alerts, card transitions, and quota changes).

## Seeing the panel in T3 Code

T3 Code renders MCP Apps inline directly beneath the tool call:

1. Connect the `continuity` MCP server to T3 Code as described in [Deployment](deployment.en.md) (`continuity-mcp` locally, or `continuity-mcp --proxy ssh://HOST` for a remote state host).
2. Ask the assistant to call `continuity_status_panel` (omit `project_id` to use the current workspace project, or pass a specific `project_id`).
3. The status panel renders inline under the tool call. Because `continuity_status_panel` is declared read-only, T3 Code can run the 15-second refresh polls without prompting for write approval.

## Seeing the panel in Antigravity

Antigravity exposes `continuity_status_panel` on both the `aux_pane` (side tab beside the conversation) and `global` (full-width sidebar view) entrypoints:

1. Make sure the `continuity-plane` plugin is installed and active (`continuity doctor --agy --root .`; see [Deployment](deployment.en.md#antigravity-cli-plugin)).
2. Open the panel in any of three ways:
   - **Side pane (`aux_pane`)**: open the `+` menu in the conversation side pane and pick **Continuity**, or call `continuity_status_panel` in chat to keep it open beside the conversation.
   - **Full-width view (`global`)**: select **Continuity** from the left sidebar for a full-width dashboard.
   - **Direct tool call**: call `continuity_status_panel(project_id="...")` to inspect a specific project.

Entrypoint launches call the tool with empty `{}` arguments. The server automatically resolves the workspace project or the most active registered project, and you can switch projects from the top bar.

## Web board deep links

When `continuity web` (or `continuity web service install`) is running on the state host, `continuity_status_panel` reads `web_server_info.current_url()` and turns `Board ↗` and card IDs into clickable deep links (opened via `ui/open-link`). When the web board is not running, links are omitted cleanly.

```bash
continuity web --open
```

## Notes and limits

- Strictly read-only: no dispatch, stop, status update, or review actions are exposed in this panel.
- Self-contained single HTML document (~50 KB, inline CSS and JS): no external CDN or font requests, light/dark host theming, and CJK-safe wrapping.
- Hosts that do not support MCP Apps still receive a concise plain-text summary from `continuity_status_panel`.
