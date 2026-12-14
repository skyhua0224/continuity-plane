"""MCP App status panel tests: resource contract, offline HTML, adapter snapshot."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from continuity_plane import (
    dispatch_health,
    mcp_proxy,
    status_panel,
    subscription_quota,
    web_server_info,
)
from continuity_plane.collaboration_registry import (
    _record_change,
    add_task,
    project_data_dir,
    register_project,
    update_task,
)
from continuity_plane.runtime_origin import current as current_origin
from tests.test_agent_tools import McpSession


class StatusPanelHtmlContractTests(unittest.TestCase):
    def test_html_has_no_external_fetches_and_stays_under_size_budget(self) -> None:
        html = status_panel.load_panel_html()
        encoded = html.encode("utf-8")
        self.assertGreater(len(encoded), 1000)
        self.assertLessEqual(len(encoded), status_panel.MAX_HTML_BYTES)
        self.assertTrue(html.lstrip().startswith("<!DOCTYPE html>"))

        # Strict offline / no-CDN guarantees.
        forbidden = (
            r"\bfetch\s*\(",
            r"\bXMLHttpRequest\b",
            r"\bWebSocket\b",
            r"<script\b[^>]*\bsrc\s*=",
            r"<link\b[^>]*\bhref\s*=",
            r"@import\b",
            r"url\(\s*['\"]?https?://",
            r"https?://",
        )
        for pattern in forbidden:
            self.assertIsNone(
                re.search(pattern, html, re.IGNORECASE),
                f"status_panel.html must not match forbidden external pattern {pattern!r}",
            )

        # Required SEP-1865 host bridge methods & theming hooks.
        for token in (
            "ui/initialize",
            "ui/notifications/initialized",
            "ui/notifications/tool-input",
            "ui/notifications/tool-result",
            "ui/notifications/host-context-changed",
            "ui/notifications/size-changed",
            "ui/open-link",
            "ui/resource-teardown",
            "tools/call",
            "continuity_status_panel",
            "--color-background-primary",
            "--color-text-primary",
            "PingFang SC",
        ):
            self.assertIn(token, html)


class StatusPanelAdapterSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.data = base / "data"
        self.repo = base / "repo"
        self.repo.mkdir()
        register_project(self.data, project_id="alpha", control_root=self.repo)
        self.project_dir = project_data_dir(self.data, "alpha")
        self.now = datetime(2026, 12, 14, 12, 0, 0, tzinfo=UTC)
        self.reset_at = (self.now + timedelta(hours=2)).isoformat()

        # Cards: queued, active (2 jobs), ready-for-review, blocked (with CJK reason).
        def make_card(
            task_id: str,
            title: str,
            *,
            status: str,
            assignee: str,
            priority: str = "p1",
            blocked_reason: str | None = None,
        ) -> None:
            add_task(
                self.data,
                project_id="alpha",
                task_id=task_id,
                lane_id="main",
                mode="patch",
                priority=priority,
                title=title,
                objective=title,
                next_action="work",
                exit_criteria=["done"],
                assignee=assignee,
                actor="controller",
            )
            if status != "queued" or blocked_reason:
                update_task(
                    self.data,
                    project_id="alpha",
                    task_id=task_id,
                    status=status,
                    blocked_reason=blocked_reason,
                    actor="controller",
                )

        make_card("card-run", "运行中的任务卡", status="dispatched", assignee="worker-neon")
        make_card("card-stall", "Stalled indexing task", status="dispatched", assignee="worker-codex")
        add_task(
            self.data,
            project_id="alpha",
            task_id="card-queued",
            lane_id="main",
            mode="patch",
            priority="p2",
            title="Queued follow-up",
            objective="Queued follow-up",
            next_action="wait",
            exit_criteria=["done"],
            actor="controller",
        )
        make_card("card-review", "待审查状态面板", status="ready-for-review", assignee="worker-opus")
        make_card(
            "card-blocked",
            "Blocked login task",
            status="blocked",
            assignee="worker-codex",
            priority="p0",
            blocked_reason="需要重新登录执行节点账号",
        )

        # Adapters + quota snapshot + dispatch-health pause.
        adapters = {
            "gpt-5": {
                "provider": "codex",
                "official_subscription": True,
                "account": "acct-main",
            },
            "glm-wrapper": {
                "provider": "codex",
                "model": "glm-x",
            },
        }
        (self.data / "executor-adapters.json").write_text(
            json.dumps(adapters), encoding="utf-8"
        )
        subscription_quota.record(
            self.data,
            "alpha",
            "gpt-5",
            used_percent=92,
            resets_at=self.reset_at,
            source="test:native",
            official_subscription=True,
            now=self.now,
        )
        dispatch_health.record(
            self.data,
            "alpha",
            current_origin("codex"),
            "glm-wrapper",
            {
                "failure_class": "rate-limit",
                "available_at": self.reset_at,
                "provider_message": "429 Too Many Requests",
            },
            task_id="card-stall",
            attempt_id="job-stall",
            now=self.now,
        )

        # 25 events to verify latest-20 cap and newest-first order.
        for idx in range(25):
            _record_change(
                self.data,
                "alpha",
                "worker.progress",
                "card-run",
                actor="worker-neon",
                note=f"milestone-{idx}",
            )

        # Fake jobs from list_jobs to keep liveness deterministic without spawning PIDs.
        self.fake_jobs = {
            "items": [
                {
                    "job_id": "job-run",
                    "task_id": "card-run",
                    "status": "running",
                    "model": "gpt-5",
                    "channel": "gpt",
                    "assignee": "worker-neon",
                    "dispatched_at": "2026-12-14T11:55:00+00:00",
                    "liveness": {
                        "runner": "alive",
                        "worker": "alive",
                        "idle_seconds": 18,
                        "last_output_at": "2026-12-14T11:59:42+00:00",
                    },
                },
                {
                    "job_id": "job-stall",
                    "task_id": "card-stall",
                    "status": "running",
                    "model": "glm-wrapper",
                    "channel": "glm",
                    "assignee": "worker-codex",
                    "dispatched_at": "2026-12-14T11:30:00+00:00",
                    "liveness": {
                        "runner": "alive",
                        "worker": "alive",
                        "idle_seconds": 420,
                        "last_output_at": "2026-12-14T11:53:00+00:00",
                    },
                },
                {
                    "job_id": "job-done",
                    "task_id": "card-review",
                    "status": "completed",
                    "model": "gpt-5",
                    "channel": "gpt",
                    "assignee": "worker-opus",
                    "dispatched_at": "2026-12-14T11:00:00+00:00",
                    "finished_at": "2026-12-14T11:20:00+00:00",
                },
            ]
        }

    def test_adapter_snapshot_with_board_links_and_without(self) -> None:
        # 1) Without running web server: board_url and card_url are None.
        with mock.patch(
            "continuity_plane.worker_dispatch.list_jobs",
            return_value=self.fake_jobs,
        ):
            snap_no_web = status_panel.build_snapshot(
                self.data, project_id="alpha", now=self.now
            )

        self.assertEqual(snap_no_web["schema_version"], status_panel.STATUS_PANEL_SCHEMA)
        self.assertEqual(snap_no_web["project_id"], "alpha")
        self.assertIsNone(snap_no_web["board_url"])
        self.assertEqual(
            snap_no_web["summary"],
            {
                "project_id": "alpha",
                "running": 2,
                "queued": 1,
                "stalled": 1,
                "needs_review": 1,
                "blocked": 1,
                "quota_warnings": 2,
                "open": 5,
            },
        )
        jobs_by_id = {j["job_id"]: j for j in snap_no_web["jobs"]}
        self.assertEqual(jobs_by_id["job-run"]["liveness"], "alive")
        self.assertFalse(jobs_by_id["job-run"]["stalled"])
        self.assertEqual(jobs_by_id["job-run"]["silent_seconds"], 18)
        self.assertEqual(jobs_by_id["job-run"]["title"], "运行中的任务卡")
        self.assertIsNone(jobs_by_id["job-run"]["card_url"])

        self.assertEqual(jobs_by_id["job-stall"]["liveness"], "stalled")
        self.assertTrue(jobs_by_id["job-stall"]["stalled"])
        self.assertEqual(jobs_by_id["job-stall"]["stall_reason"], "silent")
        self.assertEqual(jobs_by_id["job-stall"]["silent_seconds"], 420)

        self.assertEqual(len(snap_no_web["attention"]["ready_for_review"]), 1)
        self.assertEqual(
            snap_no_web["attention"]["ready_for_review"][0]["task_id"], "card-review"
        )
        self.assertEqual(len(snap_no_web["attention"]["blocked"]), 1)
        self.assertEqual(
            snap_no_web["attention"]["blocked"][0]["blocked_reason"],
            "需要重新登录执行节点账号",
        )

        quota_by_model = {m["model"]: m for m in snap_no_web["quota"]["models"]}
        self.assertEqual(quota_by_model["gpt-5"]["account"], "acct-main")
        self.assertEqual(quota_by_model["gpt-5"]["remaining_percent"], 8.0)
        self.assertEqual(quota_by_model["gpt-5"]["remaining_label"], "8% left")
        self.assertEqual(quota_by_model["gpt-5"]["resets_at"], self.reset_at)
        self.assertTrue(quota_by_model["gpt-5"]["warning"])
        self.assertEqual(quota_by_model["glm-wrapper"]["status"], "paused")
        self.assertTrue(quota_by_model["glm-wrapper"]["warning"])
        self.assertEqual(quota_by_model["glm-wrapper"]["resets_at"], self.reset_at)

        self.assertEqual(len(snap_no_web["events"]), 20)
        self.assertEqual(snap_no_web["events"][0]["detail"], "milestone-24")
        self.assertEqual(snap_no_web["events"][-1]["detail"], "milestone-5")

        # 2) With live web server recorded in server.json: deep links populate.
        web_server_info.write_server_info(
            self.data, "http://127.0.0.1:8765", pid=os.getpid()
        )
        with mock.patch(
            "continuity_plane.worker_dispatch.list_jobs",
            return_value=self.fake_jobs,
        ):
            snap_web = status_panel.build_snapshot(
                self.data, project_id="alpha", now=self.now
            )

        self.assertEqual(snap_web["board_url"], "http://127.0.0.1:8765/#/projects/alpha")
        self.assertEqual(
            snap_web["jobs"][0]["card_url"],
            f"http://127.0.0.1:8765/#/projects/alpha/cards/{snap_web['jobs'][0]['task_id']}",
        )
        self.assertEqual(
            snap_web["attention"]["blocked"][0]["card_url"],
            "http://127.0.0.1:8765/#/projects/alpha/cards/card-blocked",
        )

        summary_text = status_panel.render_summary_text(snap_web)
        self.assertIn("[alpha] running=2 queued=1 stalled=1 needs-review=1 blocked=1 quota-warnings=2", summary_text)
        self.assertIn("Board: http://127.0.0.1:8765/#/projects/alpha", summary_text)
        self.assertIn("需要重新登录执行节点账号", summary_text)


class StatusPanelMcpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.data = base / "data"
        self.repo = base / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("CONTINUITY_")
        }
        self.env["CONTINUITY_DATA_ROOT"] = str(self.data)
        self.sessions: list[McpSession] = []

    def tearDown(self) -> None:
        for session in self.sessions:
            session.close()

    def _start_session(self) -> McpSession:
        session = McpSession(self.env)
        self.sessions.append(session)
        return session

    def test_mcp_tool_metadata_resource_read_and_empty_args_call(self) -> None:
        register_project(self.data, project_id="alpha", control_root=self.repo)
        register_project(self.data, project_id="beta", control_root=self.repo)
        add_task(
            self.data,
            project_id="beta",
            task_id="beta-review",
            lane_id="main",
            mode="patch",
            priority="p1",
            title="Beta review card",
            objective="Beta review card",
            next_action="review",
            exit_criteria=["done"],
            actor="controller",
        )
        update_task(
            self.data,
            project_id="beta",
            task_id="beta-review",
            status="ready-for-review",
            actor="controller",
        )

        session = self._start_session()
        init = session.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {
                    "extensions": {
                        "io.modelcontextprotocol/ui": {
                            "mimeTypes": [status_panel.STATUS_PANEL_MIME_TYPE]
                        }
                    }
                },
                "clientInfo": {"name": "test-host"},
            },
        )
        self.assertIn("resources", init["result"]["capabilities"])

        tools = session.request("tools/list")["result"]["tools"]
        panel_tool = next(
            t for t in tools if t["name"] == "continuity_status_panel"
        )
        self.assertTrue(panel_tool["annotations"]["readOnlyHint"])
        self.assertFalse(panel_tool["annotations"]["destructiveHint"])
        self.assertEqual(panel_tool["inputSchema"]["required"], [])
        self.assertIn("project_id", panel_tool["inputSchema"]["properties"])
        self.assertEqual(
            panel_tool["_meta"]["ui"]["resourceUri"], status_panel.STATUS_PANEL_URI
        )
        self.assertEqual(panel_tool["_meta"]["ui"]["visibility"], ["model", "app"])
        entrypoints = panel_tool["_meta"]["com.google.antigravity/ui"]["entrypoints"]
        self.assertEqual(
            [e["type"] for e in entrypoints], ["aux_pane", "global"]
        )

        # resources/list & resources/read
        listed = session.request("resources/list")["result"]["resources"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["uri"], status_panel.STATUS_PANEL_URI)
        self.assertEqual(listed[0]["mimeType"], status_panel.STATUS_PANEL_MIME_TYPE)

        read_reply = session.request(
            "resources/read", {"uri": status_panel.STATUS_PANEL_URI}
        )["result"]
        self.assertEqual(len(read_reply["contents"]), 1)
        content = read_reply["contents"][0]
        self.assertEqual(content["uri"], status_panel.STATUS_PANEL_URI)
        self.assertEqual(content["mimeType"], status_panel.STATUS_PANEL_MIME_TYPE)
        self.assertTrue(content["text"].lstrip().startswith("<!DOCTYPE html>"))
        self.assertIs(content["_meta"]["ui"]["prefersBorder"], False)

        missing = session.request("resources/read", {"uri": "ui://continuity/nope.html"})
        self.assertEqual(missing["error"]["code"], -32002)

        # Empty {} call (as Antigravity aux_pane / global entrypoints invoke it)
        # must succeed even with multiple registered projects, picking the active one.
        call_empty = session.request(
            "tools/call", {"name": "continuity_status_panel", "arguments": {}}
        )["result"]
        self.assertFalse(call_empty.get("isError"))
        self.assertIn("text", call_empty["content"][0])
        self.assertIn("[beta]", call_empty["content"][0]["text"])
        structured = call_empty["structuredContent"]
        self.assertEqual(structured["project_id"], "beta")
        self.assertEqual(structured["summary"]["needs_review"], 1)
        self.assertEqual(
            sorted(p["project_id"] for p in structured["projects"]),
            ["alpha", "beta"],
        )

        # Explicit project_id selects alpha.
        call_alpha = session.request(
            "tools/call",
            {"name": "continuity_status_panel", "arguments": {"project_id": "alpha"}},
        )["result"]
        self.assertFalse(call_alpha.get("isError"))
        self.assertEqual(call_alpha["structuredContent"]["project_id"], "alpha")

        # Unknown explicit project_id returns a clean MCP tool error.
        call_bad = session.request(
            "tools/call",
            {"name": "continuity_status_panel", "arguments": {"project_id": "missing"}},
        )["result"]
        self.assertTrue(call_bad.get("isError"))

    def test_empty_data_root_returns_empty_panel_without_error(self) -> None:
        session = self._start_session()
        session.request("initialize", {"protocolVersion": "2025-06-18"})
        reply = session.request(
            "tools/call", {"name": "continuity_status_panel", "arguments": {}}
        )["result"]
        self.assertFalse(reply.get("isError"))
        self.assertIsNone(reply["structuredContent"]["project_id"])
        self.assertIn("no registered projects", reply["content"][0]["text"])

    def test_mcp_proxy_forwards_resources_when_remote_advertises_capability(self) -> None:
        package_root = str(Path(__file__).resolve().parents[1])
        env = {**self.env, "PYTHONPATH": package_root}

        def start_remote():
            return subprocess.Popen(
                [sys.executable, "-m", "continuity_plane.codex_mcp_server"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                env=env,
            )

        proxy = mcp_proxy.McpProxy(
            start_remote,
            server="continuity-mcp",
            label="test-remote",
            data_root=self.data / "proxy-cache",
        )
        try:
            init = proxy.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                }
            )
            self.assertIn("resources", init["result"]["capabilities"])
            listed = proxy.handle(
                {"jsonrpc": "2.0", "id": 2, "method": "resources/list"}
            )
            self.assertEqual(
                listed["result"]["resources"][0]["uri"],
                status_panel.STATUS_PANEL_URI,
            )
            fetched = proxy.handle(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "resources/read",
                    "params": {"uri": status_panel.STATUS_PANEL_URI},
                }
            )
            self.assertEqual(
                fetched["result"]["contents"][0]["mimeType"],
                status_panel.STATUS_PANEL_MIME_TYPE,
            )
        finally:
            proxy._drop_session()


if __name__ == "__main__":
    unittest.main()
