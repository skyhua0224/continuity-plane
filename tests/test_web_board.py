"""Tests for ``continuity web`` read-only live board, API, security, SSE and service."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from continuity_plane import cli, goals, supervisor, web_board, web_server_info, web_service
from continuity_plane.collaboration_registry import (
    _record_change,
    add_task,
    project_data_dir,
    register_project,
    update_task,
)
from continuity_plane.worker_amendments import amend

try:
    import playwright.sync_api as _playwright_sync_api  # noqa: F401

    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, body
    finally:
        conn.close()


class _BoardFixtureMixin:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"
        self.repo = self.root / "repo"
        self.repo.mkdir(parents=True, exist_ok=True)
        register_project(
            self.data,
            project_id="alpha",
            control_root=self.repo,
            repository_roots=[self.repo],
        )
        goals.set_goal(
            self.data,
            "alpha",
            title="Ship read-only web board",
            description="Observe projects and live workers safely.",
            success_criteria=["All API fields whitelisted", "SSE streams updates"],
            actor="owner",
        )
        goals.add_milestone(
            self.data,
            "alpha",
            milestone_id="m1",
            title="Phase 1",
            actor="owner",
        )
        add_task(
            self.data,
            project_id="alpha",
            task_id="card-1",
            lane_id="lane-1",
            mode="patch",
            priority="p1",
            title="Build live roster <script>alert('xss')</script>",
            objective="Build live roster",
            next_action="Implement roster",
            exit_criteria=["Roster renders live jobs"],
            assignee="worker-one",
            body="## Scope\nImplement roster with `liveness` and [docs](https://example.com).",
            milestone_id="m1",
            actor="owner",
        )
        update_task(
            self.data,
            project_id="alpha",
            task_id="card-1",
            status="ready-for-review",
            branch="feat/live-roster",
            report={
                "text": (
                    "# Report <img src=x onerror=alert(1)>\n\n"
                    "- Verified [safe link](https://example.org/spec)\n"
                    "- Blocked [bad link](javascript:alert(2))\n\n"
                    "```python\nprint('<b>ok</b>')\n```\n"
                )
            },
            actor="worker-one",
        )
        amend(
            self.data,
            project_id="alpha",
            task_id="card-1",
            text="Keep API responses strictly whitelisted.",
            actor="controller-one",
        )
        add_task(
            self.data,
            project_id="alpha",
            task_id="card-2",
            lane_id="lane-1",
            mode="patch",
            priority="p2",
            title="Queued follow-up card",
            objective="Follow-up work",
            next_action="Wait for card-1",
            exit_criteria=["Done"],
            assignee="worker-two",
            body="Pending card body.",
            milestone_id="m1",
            actor="owner",
        )
        self.planted_secret = "super-secret-controller-token-99887766"
        self._plant_running_job("alpha", "card-1", self.planted_secret)
        _record_change(
            self.data,
            "alpha",
            "board.post",
            "card-1",
            author="worker-one",
            topic="status",
            body="Posted a shared board update.",
            controller_token=self.planted_secret,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _plant_running_job(
        self, project_id: str, task_id: str, secret_token: str
    ) -> None:
        proj = project_data_dir(self.data, project_id)
        job_id = "job-live-001"
        job_dir = proj / "worker-jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        now_iso = "2026-12-09T12:00:00+00:00"
        pid = os.getpid()
        identity = supervisor._process_identity(pid)
        job_doc = {
            "job_id": job_id,
            "task_id": task_id,
            "job_status": "running",
            "status": "running",
            "model": "test-model-a",
            "channel": "test-channel",
            "assignee": "worker-one",
            "runner_pid": pid,
            "runner_identity": identity,
            "worker_pid": pid,
            "worker_identity": identity,
            "dispatched_at": now_iso,
            "started_at": now_iso,
            "controller_token": secret_token,
            "auto_resume_waiting": {
                "reason": "rate-limit",
                "resume_at": "2026-12-09T12:05:00+00:00",
                "attempt": 1,
                "controller_token": secret_token,
            },
            "job_dir": str(job_dir),
        }
        (job_dir / "job.json").write_text(
            json.dumps(job_doc, indent=2), encoding="utf-8"
        )
        (job_dir / "output.jsonl").write_text('{"line": 1}\n', encoding="utf-8")
        index_doc = {task_id: job_doc}
        (proj / "worker-jobs.json").write_text(
            json.dumps(index_doc, indent=2), encoding="utf-8"
        )
        (proj / "worker-job-history.json").write_text(
            json.dumps({job_id: job_doc}, indent=2), encoding="utf-8"
        )


class WebServerInfoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data = Path(self._tmp.name) / "data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_server_json_lifecycle_and_current_url(self) -> None:
        self.assertIsNone(web_server_info.current_url(self.data))
        rec = web_server_info.write_server_info(
            self.data, "http://127.0.0.1:8765/", pid=os.getpid()
        )
        path = web_server_info.server_info_path(self.data)
        self.assertTrue(path.is_file())
        self.assertEqual(rec["url"], "http://127.0.0.1:8765")
        self.assertEqual(rec["pid"], os.getpid())
        self.assertIn("started_at", rec)
        self.assertEqual(
            web_server_info.current_url(self.data), "http://127.0.0.1:8765"
        )

        # Mismatched pid_identity must be treated as stale.
        web_server_info.write_server_info(
            self.data,
            "http://127.0.0.1:8765",
            pid=os.getpid(),
            pid_identity="wrong-boot-id:999999",
        )
        self.assertIsNone(web_server_info.current_url(self.data))

        # Non-existent / dead pid must return None.
        web_server_info.write_server_info(
            self.data, "http://127.0.0.1:8765", pid=999_999_991, pid_identity=""
        )
        with patch.object(supervisor, "_alive", return_value=False):
            self.assertIsNone(web_server_info.current_url(self.data))

        # Remove only removes when pid matches (if specified).
        self.assertFalse(web_server_info.remove_server_info(self.data, pid=os.getpid()))
        self.assertTrue(path.exists())
        self.assertTrue(
            web_server_info.remove_server_info(self.data, pid=999_999_991)
        )
        self.assertFalse(path.exists())


class WebBoardApiAndSecurityTests(_BoardFixtureMixin, unittest.TestCase):
    def _start_server(self, **kwargs):
        server, token_path = web_board.create_server(
            data_root=self.data,
            port=0,
            sse_poll_interval=0.05,
            jobs_cache_ttl=0.0,
            **kwargs,
        )
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server, token_path

    def test_api_endpoints_and_field_whitelisting(self) -> None:
        server, token_path = self._start_server(host="127.0.0.1")
        self.assertIsNone(token_path)
        port = server.server_address[1]

        (self.data / "executor-adapters.json").write_text(
            json.dumps({"test-model-a": {"provider": "claude", "account": "private", "account_home": "/secret/home"}}),
            encoding="utf-8",
        )
        code, _, body = _http_request(port, "GET", "/api/quota")
        self.assertEqual(code, 200)
        quota = json.loads(body)
        self.assertEqual(quota["accounts"][0]["label"], "private")
        self.assertNotIn("/secret/home", body.decode("utf-8"))
        code, _, body = _http_request(port, "GET", "/api/quota/t3")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["version"], 1)

        # 1. Projects list
        code, headers, body = _http_request(port, "GET", "/api/projects")
        self.assertEqual(code, 200)
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertIn("script-src 'self'", headers.get("content-security-policy", ""))
        self.assertNotIn(self.planted_secret, body.decode("utf-8"))
        projects = json.loads(body)["projects"]
        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]["project_id"], "alpha")
        self.assertEqual(projects[0]["open_count"], 2)
        self.assertEqual(projects[0]["running_count"], 1)
        self.assertEqual(projects[0]["review_count"], 1)

        # 2. Project overview
        code, _, body = _http_request(port, "GET", "/api/projects/alpha")
        self.assertEqual(code, 200)
        self.assertNotIn(self.planted_secret, body.decode("utf-8"))
        overview = json.loads(body)
        self.assertEqual(overview["goal"]["title"], "Ship read-only web board")
        self.assertEqual(len(overview["milestones"]), 1)
        self.assertEqual(overview["milestones"][0]["milestone_id"], "m1")
        self.assertEqual(overview["counts"]["by_status"]["ready-for-review"], 1)

        # 3. Project jobs with liveness & whitelisting
        code, _, body = _http_request(port, "GET", "/api/projects/alpha/jobs")
        self.assertEqual(code, 200)
        text = body.decode("utf-8")
        self.assertNotIn(self.planted_secret, text)
        self.assertNotIn("controller_token", text)
        jobs = json.loads(text)["items"]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["task_id"], "card-1")
        self.assertEqual(jobs[0]["model"], "test-model-a")
        self.assertEqual(jobs[0]["liveness"]["runner"], "alive")
        self.assertEqual(jobs[0]["liveness"]["waiting"], "auto-resume")
        self.assertIsInstance(jobs[0]["liveness"]["idle_seconds"], int)
        self.assertEqual(jobs[0]["auto_resume_waiting"]["reason"], "rate-limit")

        # 4. Cards list with status & query filters
        code, _, body = _http_request(
            port, "GET", "/api/projects/alpha/cards?status=review&q=roster"
        )
        self.assertEqual(code, 200)
        cards = json.loads(body)["items"]
        self.assertEqual([c["task_id"] for c in cards], ["card-1"])

        # 5. Card detail with amendments, verification, bounded report
        code, _, body = _http_request(port, "GET", "/api/projects/alpha/cards/card-1")
        self.assertEqual(code, 200)
        text = body.decode("utf-8")
        self.assertNotIn(self.planted_secret, text)
        detail = json.loads(text)
        self.assertEqual(detail["branch"], "feat/live-roster")
        self.assertEqual(len(detail["amendments"]), 1)
        self.assertIn("strictly whitelisted", detail["amendments"][0]["text"])
        self.assertIn("# Report", detail["report_text"])
        self.assertIn("verification", detail)

        # 6. Events feed including board.post kind filter and whitelisting
        code, _, body = _http_request(
            port, "GET", "/api/projects/alpha/events?kind=board.post"
        )
        self.assertEqual(code, 200)
        text = body.decode("utf-8")
        self.assertNotIn(self.planted_secret, text)
        self.assertNotIn("controller_token", text)
        events = json.loads(text)["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "board.post")
        self.assertEqual(events[0]["author"], "worker-one")

        # 7. Read-only: non-GET/HEAD methods receive 405
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            code, hdrs, _ = _http_request(port, method, "/api/projects")
            self.assertEqual(code, 405, f"{method} should be 405")
            self.assertEqual(hdrs.get("allow"), "GET, HEAD")

        # HEAD works on read routes
        code, _, body = _http_request(port, "HEAD", "/api/projects")
        self.assertEqual(code, 200)
        self.assertEqual(body, b"")

    def test_mtime_cache_avoids_reparsing_unchanged_ledger(self) -> None:
        store = web_board.WebBoardStore(self.data)
        with patch("continuity_plane.web_board.BoardModel.load", wraps=web_board.BoardModel.load, autospec=True) as spy:
            first = store.get_project_overview("alpha")
            second = store.get_project_overview("alpha")
            self.assertIsNotNone(first)
            self.assertEqual(first["counts"], second["counts"])
            self.assertEqual(spy.call_count, 1)

            # Mutating the ledger invalidates the cache on next read.
            add_task(
                self.data,
                project_id="alpha",
                task_id="card-3",
                lane_id="lane-1",
                mode="patch",
                priority="p2",
                title="Another card",
                objective="Test cache invalidation",
                next_action="Verify reload",
                exit_criteria=["Cache invalidates"],
                assignee="worker-three",
                body="Cache invalidation check.",
                actor="owner",
            )
            third = store.get_project_overview("alpha")
            self.assertEqual(third["counts"]["all"], first["counts"]["all"] + 1)
            self.assertEqual(spy.call_count, 2)

    def test_token_enforcement_for_non_loopback_bind(self) -> None:
        server, token_path = self._start_server(host="0.0.0.0")
        self.assertIsNotNone(token_path)
        assert token_path is not None
        self.assertTrue(token_path.is_file())
        if os.name != "nt":
            mode = stat.S_IMODE(token_path.stat().st_mode)
            self.assertEqual(mode, 0o600)
        token = server.auth_token
        self.assertIsNotNone(token)
        assert token is not None
        port = server.server_address[1]

        # Simulate a client outside loopback/allow-cidr.
        with patch.object(web_board.WebBoardHandler, "_client_ip", return_value="198.51.100.25"):
            # Unauthenticated request -> 401
            code, _, _ = _http_request(port, "GET", "/api/projects")
            self.assertEqual(code, 401)

            # Query token is rejected on API routes.
            code, _, _ = _http_request(
                port, "GET", f"/api/projects?token={token}"
            )
            self.assertEqual(code, 401)

            # Wrong bearer token -> 401
            code, _, _ = _http_request(
                port, "GET", "/api/projects", headers={"Authorization": "Bearer wrong"}
            )
            self.assertEqual(code, 401)

            # Valid bearer token -> 200
            code, _, _ = _http_request(
                port,
                "GET",
                "/api/projects",
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(code, 200)

            # One-time /?token= URL sets HttpOnly cookie and 302-redirects to /
            code, hdrs, _ = _http_request(port, "GET", f"/?token={token}")
            self.assertEqual(code, 302)
            self.assertEqual(hdrs.get("location"), "/")
            set_cookie = hdrs.get("set-cookie", "")
            self.assertIn(f"{web_board.SESSION_COOKIE_NAME}=", set_cookie)
            self.assertIn("HttpOnly", set_cookie)
            cookie_pair = set_cookie.split(";", 1)[0]

            # Subsequent API requests authenticate via the cookie.
            code, _, _ = _http_request(
                port, "GET", "/api/projects", headers={"Cookie": cookie_pair}
            )
            self.assertEqual(code, 200)

    def test_allow_cidr_bypasses_token_only_for_listed_networks(self) -> None:
        server, _ = self._start_server(
            host="0.0.0.0", allow_cidrs=["10.42.0.0/16", "192.0.2.0/24"]
        )
        port = server.server_address[1]

        # Loopback always bypasses token.
        code, _, _ = _http_request(port, "GET", "/api/projects")
        self.assertEqual(code, 200)

        # Listed CIDR bypasses token.
        with patch.object(web_board.WebBoardHandler, "_client_ip", return_value="10.42.5.9"):
            code, _, _ = _http_request(port, "GET", "/api/projects")
            self.assertEqual(code, 200)

        # Unlisted network requires token.
        with patch.object(web_board.WebBoardHandler, "_client_ip", return_value="10.43.1.1"):
            code, _, _ = _http_request(port, "GET", "/api/projects")
            self.assertEqual(code, 401)
            code, _, _ = _http_request(
                port,
                "GET",
                "/api/projects",
                headers={"X-Continuity-Token": server.auth_token or ""},
            )
            self.assertEqual(code, 200)

    def test_sse_emits_new_journal_row(self) -> None:
        server, _ = self._start_server(host="127.0.0.1")
        port = server.server_address[1]

        # Discover current high-water cursor first.
        code, _, body = _http_request(port, "GET", "/api/projects/alpha/events")
        self.assertEqual(code, 200)
        cursor = json.loads(body)["high_water_cursor"]

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            conn.request("GET", f"/api/stream?project=alpha&since={cursor}")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))

            # Read initial ready event.
            ready_block = b""
            while b"\n\n" not in ready_block:
                chunk = resp.readline()
                if not chunk:
                    break
                ready_block += chunk
            self.assertIn(b"event: ready", ready_block)

            # Append a new journal row while the stream is open.
            _record_change(
                self.data,
                "alpha",
                "board.post",
                "card-1",
                author="worker-one",
                body="Live SSE message",
                controller_token=self.planted_secret,
            )

            # Read until we receive the journal event.
            journal_block = b""
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                line = resp.readline()
                if not line:
                    break
                journal_block += line
                if b"Live SSE message" in journal_block and journal_block.endswith(b"\n\n"):
                    break
            decoded = journal_block.decode("utf-8")
            self.assertIn("event: journal", decoded)
            self.assertIn("Live SSE message", decoded)
            self.assertNotIn(self.planted_secret, decoded)
        finally:
            conn.close()

    def test_static_assets_deep_link_and_html_escaping(self) -> None:
        server, _ = self._start_server(host="127.0.0.1")
        port = server.server_address[1]

        code, hdrs, index_bytes = _http_request(port, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        index_html = index_bytes.decode("utf-8")
        self.assertIn("/static/app.css", index_html)
        self.assertIn("/static/app.js", index_html)
        # No external CDN links or inline scripts.
        self.assertNotIn("http://", index_html)
        self.assertNotIn("https://", index_html)

        code, _, js_bytes = _http_request(port, "GET", "/static/app.js")
        self.assertEqual(code, 200)
        js_text = js_bytes.decode("utf-8")
        self.assertIn("escapeHtml", js_text)
        self.assertIn("renderMarkdownSafe", js_text)
        self.assertIn("parseRoute", js_text)

        # Verify deep-link parsing, card view rendering, and HTML escaping of markup.
        node = shutil.which("node")
        if node:
            script = (
                "const fs = require('fs');\n"
                "global.window = {};\n"
                "global.document = { addEventListener() {} };\n"
                "eval(fs.readFileSync(process.argv[1], 'utf8'));\n"
                "const api = window.__continuityBoard;\n"
                "const route1 = api.parseRoute('#/projects/alpha');\n"
                "const route2 = api.parseRoute('#/projects/alpha/cards/card-1');\n"
                "const routeEncoded = api.parseRoute('#/projects/alpha/cards/card%2F1');\n"
                "const escTitle = api.escapeHtml(process.argv[2]);\n"
                "const mdHtml = api.renderMarkdownSafe(process.argv[3]);\n"
                "console.log(JSON.stringify({route1, route2, routeEncoded, escTitle, mdHtml}));\n"
            )
            detail_code, _, detail_body = _http_request(
                port, "GET", "/api/projects/alpha/cards/card-1"
            )
            self.assertEqual(detail_code, 200)
            detail = json.loads(detail_body)
            js_path = Path(web_board.__file__).resolve().parent / "web" / "app.js"
            proc = subprocess.run(
                [node, "-e", script, str(js_path), detail["title"], detail["report_text"]],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                timeout=10,
            )
            result = json.loads(proc.stdout)
            self.assertEqual(result["route1"], {"projectId": "alpha", "taskId": None})
            self.assertEqual(result["route2"], {"projectId": "alpha", "taskId": "card-1"})
            self.assertEqual(result["routeEncoded"], {"projectId": "alpha", "taskId": "card/1"})
            self.assertNotIn("<script>", result["escTitle"])
            self.assertIn("&lt;script&gt;", result["escTitle"])
            self.assertNotIn("<img", result["mdHtml"])
            self.assertNotIn('href="javascript:', result["mdHtml"])
            self.assertIn("Blocked bad link (javascript:alert(2))", result["mdHtml"])
            self.assertIn('href="https://example.org/spec"', result["mdHtml"])
            self.assertIn('rel="noopener noreferrer"', result["mdHtml"])
            self.assertIn("&lt;b&gt;ok&lt;/b&gt;", result["mdHtml"])


class WebServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / "data"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_systemd_unit_and_serve_command(self) -> None:
        cmd = web_service.serve_command(
            self.data,
            host="0.0.0.0",
            port=8899,
            public_url="http://10.0.0.2:8899",
            allow_cidrs=["10.0.0.0/24", "192.168.1.0/24"],
        )
        self.assertIn("web", cmd)
        self.assertIn("--host", cmd)
        self.assertIn("0.0.0.0", cmd)
        self.assertIn("--public-url", cmd)
        self.assertEqual(cmd.count("--allow-cidr"), 2)

        unit = web_service.systemd_unit(["/usr/bin/python3", "-m", "continuity_plane.cli", "web"])
        self.assertIn("ExecStart=/usr/bin/python3 -m continuity_plane.cli web", unit)
        self.assertIn("Restart=on-failure", unit)

        quoted = web_service.systemd_unit(["/opt/my dir/python3", "--public-url", "http://a b"])
        self.assertIn('ExecStart="/opt/my dir/python3" --public-url "http://a b"', quoted)

    def test_cli_parses_web_and_service_commands(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(
            [
                "web",
                "--host",
                "0.0.0.0",
                "--port",
                "9000",
                "--public-url",
                "http://10.0.0.5:9000",
                "--allow-cidr",
                "10.0.0.0/8",
                "--allow-cidr",
                "192.168.0.0/16",
                "--open",
            ]
        )
        self.assertEqual(args.command, "web")
        self.assertIsNone(args.web_action)
        self.assertEqual(args.host, "0.0.0.0")
        self.assertEqual(args.port, 9000)
        self.assertEqual(args.allow_cidrs, ["10.0.0.0/8", "192.168.0.0/16"])
        self.assertTrue(args.open_browser)

        svc_args = parser.parse_args(
            ["web", "service", "install", "--host", "127.0.0.1", "--no-start"]
        )
        self.assertEqual(svc_args.web_action, "service")
        self.assertEqual(svc_args.service_command, "install")
        self.assertTrue(svc_args.no_start)

    def test_service_status_reports_live_url_from_server_json(self) -> None:
        st = web_service.status(self.data)
        self.assertFalse(st["running"])
        self.assertIsNone(st["url"])
        web_server_info.write_server_info(
            self.data, "http://127.0.0.1:8765", pid=os.getpid()
        )
        st2 = web_service.status(self.data)
        self.assertTrue(st2["running"])
        self.assertEqual(st2["url"], "http://127.0.0.1:8765")
        self.assertEqual(st2["pid"], os.getpid())

    @unittest.skipUnless(sys.platform.startswith("linux"), "systemd user units are Linux")
    def test_systemd_install_restarts_and_uninstalls(self) -> None:
        config = self.root / "xdg-config"
        calls: list[tuple[str, ...]] = []

        def fake_run(*words: str):
            calls.append(words)
            return subprocess.CompletedProcess(words, 0, "", "")

        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(config)}):
            with patch.object(web_service, "_run", side_effect=fake_run):
                res = web_service.install(self.data, host="127.0.0.1", port=8765, start=True)
                self.assertEqual(res["service"], "continuity-web")
                unit = config / "systemd" / "user" / "continuity-web.service"
                self.assertTrue(unit.is_file())
                self.assertEqual(
                    calls,
                    [
                        ("systemctl", "--user", "daemon-reload"),
                        ("systemctl", "--user", "enable", "--quiet", "continuity-web"),
                        ("systemctl", "--user", "restart", "continuity-web"),
                    ],
                )
                self.assertEqual(web_service.installed(), "systemd-user")
                self.assertTrue(web_service.uninstall()["removed"])
                self.assertFalse(unit.exists())


@unittest.skipUnless(HAS_PLAYWRIGHT, "playwright is not installed")
class WebBoardBrowserSmokeTests(_BoardFixtureMixin, unittest.TestCase):
    def test_browser_loads_roster_and_deep_linked_card(self) -> None:
        from playwright.sync_api import sync_playwright

        server, _ = web_board.create_server(
            host="127.0.0.1",
            port=0,
            data_root=self.data,
            sse_poll_interval=0.1,
        )
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        url = f"http://127.0.0.1:{server.server_address[1]}/#/projects/alpha/cards/card-1"
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                page.goto(url, wait_until="networkidle")
                page.wait_for_selector("#roster-list .roster-card")
                roster_text = page.locator("#roster-list").inner_text()
                self.assertIn("card-1", roster_text)
                self.assertIn("test-model-a", roster_text)
                detail_title = page.locator("#detail-title").inner_text()
                self.assertIn("<script>alert('xss')</script>", detail_title)
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
