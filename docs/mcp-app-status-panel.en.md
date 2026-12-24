# Status page in the chat

[简体中文](mcp-app-status-panel.md) · [Documentation](README.en.md)

In clients that support [MCP Apps (SEP-1865)](https://github.com/modelcontextprotocol/ext-apps), ask the assistant to call `continuity_status_panel`. The owner panel opens in the conversation and shows open owner questions, task progress and quota.

## What the page shows

1. **Waiting for you**: open questions from assistants, the first to expire on top. A question can carry images; select a thumbnail to enlarge it. When an image belongs to an answer option, select the image. You can also enter a custom answer.
2. **May be stuck**: tasks whose process has been missing for 2 minutes, or that wrote no output for 60 minutes. A task that waits for quota is not counted. The section is hidden when it is empty.
3. **In progress**: grouped by project, with the latest remark the worker wrote. Open a task to see its last steps.
4. **Finished today**: counted in your time zone, without review and scouting tasks.
5. **Quota**: one row per account with its tightest window and reset time. An unreadable source gives its reason, and expired readings are not shown.

Queue and review counts, events and full job timelines are on the web board. The page links to it while `continuity web` runs.

The page covers all projects; pass `project_id` to show one. It refreshes every 30 seconds and stops while it is out of view. It prefers the MCP Apps host bridge. If that bridge closes between turns, a configured board reachable by T3 can keep it live with a short-lived, read-only token scoped to one project. A failed refresh shows one reason note and retains the last static content. SEP-1865 declares `connectDomains` in the resource metadata; the host uses it to construct `connect-src` CSP. See [SEP-1865 Apps UI resource metadata](https://github.com/modelcontextprotocol/ext-apps/blob/main/specification/draft/apps.mdx#csp).

An HTTP/LAN board is not a reliable fallback from an HTTPS iframe because browsers may block it as mixed content. By default, only a trusted HTTPS origin and HTTPS board URL are allowed. For the owner's HTTP trial, set `CONTINUITY_PANEL_HTTP_TRIAL=1` in both the board web-service environment and the MCP server process that provides MCP Apps tools, then set `CONTINUITY_PANEL_ALLOWED_ORIGIN` to the exact T3 panel origin (for example, `http://panel.example:8765`). The board `public_url` must also be an HTTP URL reachable from T3. For a systemd user service, run `systemctl --user edit continuity-web.service` and add `Environment=CONTINUITY_PANEL_HTTP_TRIAL=1` and `Environment=CONTINUITY_PANEL_ALLOWED_ORIGIN=http://panel.example:8765` under `[Service]`, then run `systemctl --user daemon-reload` and `systemctl --user restart continuity-web.service`. Set the same variables in the MCP server's launch environment and reconnect MCP. To turn the trial off, remove `CONTINUITY_PANEL_HTTP_TRIAL` from both process environments (or set it to `0`), restart the service and reconnect MCP; default HTTPS behavior is unchanged. `CONTINUITY_PANEL_ALLOWED_ORIGIN=null` is accepted only during the trial for sandboxed iframes with an opaque origin: any opaque-origin page holding a valid short-lived, project-scoped read-only token could read that project's panel. The token's short lifetime and read-only scope mitigate but do not remove this risk. Wildcard CORS is never enabled. Browsers may still block mixed-content requests from an HTTPS iframe to an HTTP board, so this is a roughly 10-minute connectivity trial, not a security or reachability guarantee. Reachability from a specific T3 deployment has not been verified here.

## Answering

After you choose an option or an image, or send your own text, the client opens a confirmation with the question and the answer. The answer is recorded and sent to the assistant that asked only after you confirm. The first answer counts. If the question was already answered elsewhere or has expired when you submit, the page says so and the earlier answer stays.

To ask with images:

```bash
continuity notify ask --project demo --asker my-agent --question 'Which drawing?' \
  --option 'Curve' --option 'Bars' \
  --image 'curve.png=Curve=Curve' --image 'bars.png=Bars=Bars'
```

`--image` takes `PATH=CAPTION[=OPTION]`, up to 16 images of at most 8 MiB each. Paths refer to the host that keeps the Continuity data. Images are copied into the Continuity data directory, so the originals can be deleted. `--supersedes QUESTION_ID` replaces an earlier question. The MCP tool `continuity_ask_owner` has the same parameters.

## Where it opens

- **T3 Code**: connect `continuity-mcp` as described in [Deployment](deployment.en.md); for a remote host use `continuity-mcp --proxy ssh://HOST`. The page appears below the tool call. When the bridge closes, it uses the configured reachable HTTPS board fallback; it retains the last content and shows a warning only if both paths fail.
- **Antigravity**: with the `continuity-plane` plugin enabled, open **Continuity** from the side panel's `+` menu or the left navigation, or call the tool in a conversation.
- **Other clients**: without MCP Apps the tool returns a summary plus a text view of open questions of up to 3,000 bytes.

## Quota sources

Readings that Continuity records itself appear without setup. Other sources go into `owner-panel-settings.json` in the data directory:

```json
{
  "project_names": {"demo": "Demo project"},
  "quota_labels": {"model-a": "Main account", "model-b": null},
  "quota_sources": [
    {
      "label": "Pay as you go",
      "command": ["/path/to/spend", "--today"],
      "windows": [{"name": "today", "used": "spent ([0-9.]+)", "limit": 30, "unit": "CNY"}]
    }
  ]
}
```

- `project_names`: the project names on the page; the project ID is the default.
- `quota_labels`: the row name for a model or account; `null` hides it.
- `quota_sources`: run a `command` or read a `file`. For JSON output, `used`, `resets` and `observed` are field paths such as `report.weekly.percent`. For text output, `used` is a regular expression with one group. With `limit`, `used` is an amount and becomes a percentage. Commands run at most every 5 minutes and time out after 45 seconds.

Commands run with your account's permissions, so list only programs you trust.

## Data and permissions

- The page's data does not enter the model's context; the model receives only the summary.
- `continuity_panel_data` (read-only) and `continuity_panel_answer` (asks for confirmation) serve the page only. They are offered only to clients that keep them away from the model, and never to worker sessions. The client shows the confirmation and Continuity cannot verify that it did, so use a client you trust.
- The page is one HTML file of at most 64 KB. It loads nothing from outside and follows the client's light or dark theme. The interface is Chinese when most of the content is Chinese; otherwise it follows the client's language.
- A short-lived background process gathers the project records into `owner-panel.json` in the data directory, shared by all conversations.

## Interactive answers in chat

Controllers can call `continuity_present_answer_ui` to show tables, charts, comparisons and forms in the chat, written by the model in a restricted JSX. The owner can answer a question, edit a task card or start the controller's next round; there are no other actions.

- Every button states its action, its target and the value it will write. A click takes effect at once, with no second confirmation; Continuity records which host the click came from and does not verify who clicked.
- A page expires after 24 hours, and each button works once.
- What the model writes never runs as code, and the page has no network access.
- The host must support MCP Apps; otherwise text is shown.
