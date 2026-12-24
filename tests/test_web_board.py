"""Tests for ``continuity web`` read-only live board, API, security, SSE and service."""

from __future__ import annotations

import gzip
import http.client
import io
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
from datetime import UTC, datetime
from unittest import mock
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

    def test_owner_panel_api_is_project_scoped_read_only_and_cors_limited(self) -> None:
        from continuity_plane import owner_panel_live

        origin = "https://panel.example"
        with mock.patch.dict(os.environ, {"CONTINUITY_PANEL_ALLOWED_ORIGIN": origin}):
            server, _ = self._start_server(host="127.0.0.1")
            port = server.server_address[1]
            issued = owner_panel_live.issue(self.data, "alpha")
            path = "/api/owner-panel?project=alpha"
            headers = {"Origin": origin, "Authorization": f"Bearer {issued['token']}"}

            code, response, body = _http_request(port, "GET", path, headers={"Origin": origin})
            self.assertEqual(code, 401)
            code, _, _ = _http_request(
                port, "GET", path, headers={**headers, "Origin": "https://other.example"}
            )
            self.assertEqual(code, 403)
            code, _, _ = _http_request(
                port, "GET", "/api/owner-panel?project=beta", headers=headers
            )
            self.assertEqual(code, 401)
            log = io.StringIO()
            with mock.patch("sys.stderr", log):
                code, response, body = _http_request(port, "GET", path, headers=headers)
                preflight_code, _, _ = _http_request(
                    port, "OPTIONS", path,
                    headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
                )
            self.assertEqual(code, 200)
            self.assertEqual(response.get("access-control-allow-origin"), origin)
            self.assertEqual(json.loads(body)["schema_version"], "context.owner-panel/v1alpha1")
            self.assertEqual(preflight_code, 204)
            self.assertIn(f"origin={origin}", log.getvalue())
            self.assertIn("method=GET", log.getvalue())
            self.assertIn("method=OPTIONS", log.getvalue())
            self.assertIn("status=200 token_valid=true", log.getvalue())
            self.assertIn("status=204 token_valid=false", log.getvalue())
            self.assertRegex(log.getvalue(), r"requests_per_minute=\d+")
            self.assertNotIn(issued["token"], log.getvalue())
            code, _, _ = _http_request(
                port,
                "OPTIONS",
                path,
                headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
            )
            self.assertEqual(code, 204)
            code, _, _ = _http_request(port, "POST", path, headers=headers)
            self.assertEqual(code, 403)
            self.assertFalse(owner_panel_live.authorize(self.data, issued["token"], "alpha", now=issued["expires_at"]))
            rotated = owner_panel_live.issue(self.data, "alpha")
            self.assertNotEqual(issued["token"], rotated["token"])
            self.assertFalse(owner_panel_live.authorize(self.data, issued["token"], "alpha"))
            self.assertTrue(owner_panel_live.authorize(self.data, rotated["token"], "alpha"))

    def test_http_trial_accepts_opaque_origin_only_when_enabled(self) -> None:
        from continuity_plane import owner_panel_live

        with mock.patch.dict(os.environ, {
            "CONTINUITY_PANEL_HTTP_TRIAL": "1",
            "CONTINUITY_PANEL_ALLOWED_ORIGIN": "null",
        }, clear=False):
            server, _ = self._start_server(host="127.0.0.1")
            issued = owner_panel_live.issue(self.data, "alpha")
            port = server.server_address[1]
            code, response, body = _http_request(
                port,
                "GET",
                "/api/owner-panel?project=alpha",
                headers={"Origin": "null", "Authorization": f"Bearer {issued['token']}"},
            )
        self.assertEqual(code, 200)
        self.assertEqual(response.get("access-control-allow-origin"), "null")
        self.assertEqual(json.loads(body)["schema_version"], "context.owner-panel/v1alpha1")

    def test_http_and_null_origins_and_preflight_obey_trial_flag(self) -> None:
        from continuity_plane import owner_panel_live

        server, _ = self._start_server(host="127.0.0.1")
        port = server.server_address[1]
        issued = owner_panel_live.issue(self.data, "alpha")
        for trial in (None, "0"):
            for origin in ("null", "http://panel.example"):
                with self.subTest(trial=trial, origin=origin), mock.patch.dict(os.environ, {
                    "CONTINUITY_PANEL_ALLOWED_ORIGIN": origin,
                    "CONTINUITY_PANEL_HTTP_TRIAL": trial or "0",
                }, clear=False):
                    if trial is None:
                        os.environ.pop("CONTINUITY_PANEL_HTTP_TRIAL", None)
                    self.assertIsNone(owner_panel_live.allowed_origin())
                    for method, headers in (
                        ("GET", {"Origin": origin}),
                        ("OPTIONS", {"Origin": origin, "Access-Control-Request-Method": "GET"}),
                    ):
                        code, _, _ = _http_request(port, method, "/api/owner-panel?project=alpha", headers=headers)
                        self.assertEqual(code, 403)

        for origin in ("null", "http://panel.example"):
            with self.subTest(trial="1", origin=origin), mock.patch.dict(os.environ, {
                "CONTINUITY_PANEL_ALLOWED_ORIGIN": origin,
                "CONTINUITY_PANEL_HTTP_TRIAL": "1",
            }, clear=False):
                code, response, _ = _http_request(
                    port,
                    "OPTIONS",
                    "/api/owner-panel?project=alpha",
                    headers={"Origin": origin, "Access-Control-Request-Method": "GET"},
                )
                self.assertEqual(code, 204)
                self.assertEqual(response.get("access-control-allow-origin"), origin)
                code, response, _ = _http_request(
                    port,
                    "GET",
                    "/api/owner-panel?project=alpha",
                    headers={"Origin": origin, "Authorization": f"Bearer {issued['token']}"},
                )
                self.assertEqual(code, 200)
                self.assertEqual(response.get("access-control-allow-origin"), origin)

    def test_owner_panel_token_diagnostic_resets_on_keep_alive_request(self) -> None:
        from continuity_plane import owner_panel_live

        origin = "https://panel.example"
        with mock.patch.dict(os.environ, {
            "CONTINUITY_PANEL_ALLOWED_ORIGIN": origin,
            "CONTINUITY_PANEL_HTTP_TRIAL": "0",
        }):
            server, _ = self._start_server(host="127.0.0.1")
            issued = owner_panel_live.issue(self.data, "alpha")
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
            self.addCleanup(connection.close)
            log = io.StringIO()
            with mock.patch("sys.stderr", log):
                connection.request(
                    "GET",
                    "/api/owner-panel?project=alpha",
                    headers={"Origin": origin, "Authorization": f"Bearer {issued['token']}"},
                )
                accepted = connection.getresponse()
                accepted.read()
                connection.request(
                    "GET",
                    "/api/owner-panel?project=alpha",
                    headers={"Origin": "https://other.example"},
                )
                rejected = connection.getresponse()
                rejected.read()
        self.assertEqual(accepted.status, 200)
        self.assertEqual(rejected.status, 403)
        log_lines = log.getvalue().splitlines()
        self.assertIn("status=200 token_valid=true", log_lines[0])
        self.assertIn("status=403 token_valid=false", log_lines[1])

    def test_owner_panel_head_keeps_keep_alive_framing(self) -> None:
        origin = "https://panel.example"
        with mock.patch.dict(os.environ, {
            "CONTINUITY_PANEL_ALLOWED_ORIGIN": origin,
            "CONTINUITY_PANEL_HTTP_TRIAL": "0",
        }):
            server, _ = self._start_server(host="127.0.0.1")
            connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1])
            self.addCleanup(connection.close)
            with mock.patch("sys.stderr", io.StringIO()):
                connection.request("HEAD", "/api/owner-panel?project=alpha")
                head = connection.getresponse()
                self.assertEqual(head.read(), b"")
                connection.request("GET", "/api/projects")
                after = connection.getresponse()
                after.read()
        self.assertEqual(head.status, 405)
        self.assertEqual(after.status, 200)

    def test_console_counts_and_card_order_cover_more_than_one_page(self) -> None:
        ledger_path = web_board._ledger_path(self.data, "alpha")
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
        template = ledger["tasks"][0]
        by_status = {
            "queued": 381,
            "superseded": 302,
            "ready-for-review": 151,
            "merged": 126,
            "completed": 124,
            "blocked": 86,
            "active": 22,
            "dispatched": 13,
        }
        ledger["tasks"] = []
        for index, status in enumerate(
            status for status, count in by_status.items() for _ in range(count)
        ):
            task = dict(template)
            task.update(task_id=f"large-{index:04d}", status=status, title=status)
            ledger["tasks"].append(task)
        ledger["archived_tasks"] = {}
        ledger_path.write_text(json.dumps(ledger), encoding="utf-8")

        snapshot = web_board.WebBoardStore(self.data).get_project_snapshot("alpha")
        self.assertEqual(snapshot["overview"]["completion"], {"done": 250, "total": 903, "percent": 28})
        self.assertEqual(snapshot["overview"]["lane_counts"], {"queued": 381, "working": 35, "blocked": 86, "review": 151, "done": 250})
        self.assertEqual(len(snapshot["cards"]["items"]), 500)
        self.assertTrue(snapshot["cards"]["truncated"])
        self.assertTrue(all(item["status"] not in {"completed", "merged", "superseded"} for item in snapshot["cards"]["items"]))
        next_page = web_board.WebBoardStore(self.data).get_project_cards("alpha", limit=500, offset=653)
        self.assertEqual(next_page["items"][0]["status"], "completed")

    def test_warm_project_summary_uses_cached_project_signatures(self) -> None:
        from continuity_plane.collaboration_registry import register_project

        for index in range(10):
            project_id = "alpha" if index == 0 else f"summary-{index}"
            if project_id != "alpha":
                register_project(self.data, project_id=project_id, control_root=self.repo)
                add_task(
                    self.data,
                    project_id=project_id,
                    task_id=f"{project_id}-seed",
                    lane_id="lane-1",
                    mode="patch",
                    priority="p2",
                    title="Seed card",
                    objective="Seed project data",
                    next_action="Populate the test ledger",
                    exit_criteria=["Summary cache test runs"],
                    actor="owner",
                )
            ledger_path = web_board._ledger_path(self.data, project_id)
            ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
            template = ledger["tasks"][0]
            ledger["tasks"] = []
            for card in range(1000):
                task = dict(template)
                task.update(task_id=f"{project_id}-{card}", status="queued", title="Card")
                ledger["tasks"].append(task)
            ledger_path.write_text(json.dumps(ledger), encoding="utf-8")

        store = web_board.WebBoardStore(self.data)
        store.list_projects_summary()
        started = time.perf_counter()
        summaries = store.list_projects_summary()
        elapsed = time.perf_counter() - started
        print(f"warm project summary: {elapsed * 1000:.1f} ms")
        self.assertEqual(len(summaries["projects"]), 10)
        self.assertLess(elapsed, 0.1)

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

        code, _, body = _http_request(
            port, "GET", "/api/projects/alpha/snapshot?card_limit=1&job_limit=1"
        )
        self.assertEqual(code, 200)
        snapshot = json.loads(body)
        self.assertEqual(snapshot["schema_version"], web_board.CONSOLE_SNAPSHOT_SCHEMA)
        self.assertEqual(snapshot["overview"]["completion"], {"done": 0, "total": 2, "percent": 0})
        self.assertEqual(snapshot["cards"]["limit"], 1)
        self.assertEqual(snapshot["jobs"]["limit"], 1)
        self.assertEqual(snapshot["cursor"], snapshot["events"]["high_water_cursor"])
        self.assertNotIn(str(self.root), body.decode("utf-8"))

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

    def test_sse_reconnect_resumes_after_dropped_stream_cursor(self) -> None:
        server, _ = self._start_server(host="127.0.0.1")
        port = server.server_address[1]
        cursor = web_board.latest_change_cursor(self.data, project_id="alpha")

        def open_stream(after: int):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
            conn.request("GET", f"/api/stream?project=alpha&since={after}")
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            ready = response.readline() + response.readline() + response.readline()
            self.assertIn(b"event: ready", ready)
            return conn, response

        first_conn, first_response = open_stream(cursor)
        try:
            _record_change(self.data, "alpha", "board.post", "card-1", body="before-drop")
            block = b""
            while b"\n\n" not in block:
                block += first_response.readline()
            first_id = int(next(line[4:] for line in block.splitlines() if line.startswith(b"id: ")))
            self.assertIn(b"before-drop", block)
        finally:
            first_conn.close()

        _record_change(self.data, "alpha", "board.post", "card-1", body="after-reconnect")
        second_conn, second_response = open_stream(first_id)
        try:
            block = b""
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                block += second_response.readline()
                if b"\n\n" in block and b"after-reconnect" in block:
                    break
            self.assertIn(b"after-reconnect", block)
            self.assertNotIn(b"before-drop", block)
        finally:
            second_conn.close()

    def test_static_assets_deep_link_and_html_escaping(self) -> None:
        server, _ = self._start_server(host="127.0.0.1")
        port = server.server_address[1]

        code, hdrs, index_bytes = _http_request(port, "GET", "/board/")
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

    def test_console_build_has_an_isolated_static_route(self) -> None:
        build = self.root / "console-build"
        (build / "static").mkdir(parents=True)
        assets = {
            "index.html": (b"<main>Console fixture</main>", "text/html"),
            "static/app.js": (b"export const fixture = true", "application/javascript"),
            "static/app.css": (b"body { margin: 0 }", "text/css"),
        }
        for filename, (body, _) in assets.items():
            (build / filename).write_bytes(body)
        server, _ = self._start_server(host="127.0.0.1")
        port = server.server_address[1]
        with patch.object(web_board, "_CONSOLE_ROOT", build):
            for filename, (body, mime) in assets.items():
                with self.subTest(filename=filename):
                    code, headers, actual = _http_request(port, "GET", "/console/" + filename)
                    self.assertEqual(code, 200)
                    self.assertEqual(actual, body)
                    self.assertIn(mime, headers["content-type"])
                    self.assertIn("Content-Security-Policy".lower(), headers)
            self.assertEqual(_http_request(port, "GET", "/console/")[2], assets["index.html"][0])
            self.assertIn(b"escapeHtml", _http_request(port, "GET", "/static/app.js")[2])
            for path in ("/console/../pyproject.toml", "/console/missing.js"):
                self.assertEqual(_http_request(port, "GET", path)[0], 404)
            self.assertIn(b'href="/console/"', _http_request(port, "GET", "/board/")[2])
        with patch.object(web_board, "_CONSOLE_ROOT", self.root / "not-built"):
            self.assertEqual(_http_request(port, "GET", "/console/")[0], 404)
            self.assertEqual(_http_request(port, "GET", "/board/")[0], 200)

    def test_front_page_opens_the_console(self) -> None:
        server, _ = self._start_server(host="127.0.0.1")
        port = server.server_address[1]
        for path, target in (("/", "/console/"), ("/index.html", "/console/"), ("/console", "/console/"), ("/board", "/board/")):
            with self.subTest(path=path):
                code, headers, body = _http_request(port, "GET", path)
                self.assertEqual((code, headers.get("location"), body), (302, target, b""))

    def test_packaged_console_matches_the_web_console_build(self) -> None:
        repo = Path(web_board.__file__).resolve().parent.parent
        dist = repo / "web-console" / "dist"
        if not dist.is_dir():
            self.skipTest("web-console build is not part of this tree")
        for sources, packaged in ((("web",), "console"), (("mcp", "answer"), "mcp")):
            built = {p.relative_to(dist / source): p.read_bytes()
                     for source in sources for p in (dist / source).rglob("*") if p.is_file()}
            root = repo / "continuity_plane" / "web" / packaged
            shipped = {p.relative_to(root): p.read_bytes()
                       for p in root.rglob("*") if p.is_file()}
            self.assertEqual(sorted(map(str, built)), sorted(map(str, shipped)))
            self.assertEqual(built, shipped, "copy web-console/dist into the package after a build")

    def test_console_assets_are_available_as_package_resources(self) -> None:
        for filename in (
            "console/index.html",
            "console/static/app.css",
            "console/static/app.js",
            "mcp/panel.html",
        ):
            with self.subTest(filename=filename):
                self.assertTrue(web_board._load_static_asset(filename))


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

        url = f"http://127.0.0.1:{server.server_address[1]}/board/#/projects/alpha/cards/card-1"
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


class CompressionTests(unittest.TestCase):
    def test_large_answers_are_compressed_only_when_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, _ = web_board.create_server(data_root=Path(tmp), host="127.0.0.1", port=0)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

            def get(encoding: str | None):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
                self.addCleanup(conn.close)
                conn.request("GET", "/static/app.js", headers={"Accept-Encoding": encoding} if encoding else {})
                response = conn.getresponse()
                return response, response.read()

            plain, text = get(None)
            packed, data = get("gzip, deflate")
            refused, raw = get("gzip;q=0")
            self.assertIsNone(plain.getheader("Content-Encoding"))
            self.assertEqual(packed.getheader("Content-Encoding"), "gzip")
            self.assertEqual(gzip.decompress(data), text)
            self.assertLess(len(data), len(text) // 2)
            self.assertIsNone(refused.getheader("Content-Encoding"))
            self.assertEqual(raw, text)


class JobsCacheTests(unittest.TestCase):
    """A busy project must not make the page wait for a rebuild."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = web_board.WebBoardStore(Path(self.tmp.name), jobs_cache_ttl=0.01)
        self.store._project_snapshot = lambda _project: {"tasks_by_id": {}}

    def test_stale_jobs_are_returned_while_one_rebuild_runs(self) -> None:
        release = threading.Event()
        started = threading.Event()
        calls: list[int] = []

        def slow_list(*_args, **_kwargs):
            calls.append(1)
            if len(calls) > 1:
                started.set()
                release.wait(5)
            return {"items": [{"job_id": f"job-{len(calls)}", "status": "running"}]}

        with mock.patch(
            "continuity_plane.worker_dispatch.list_jobs", side_effect=slow_list
        ), mock.patch.object(web_board, "JOBS_BUILD_DUTY", 0.0):
            self.addCleanup(release.set)
            first = self.store._jobs_for_project_cached("alpha")
            self.assertTrue(started.wait(5))
            time.sleep(0.05)
            before = time.monotonic()
            again = [self.store._jobs_for_project_cached("alpha") for _ in range(5)]
            self.assertLess(time.monotonic() - before, 1.0)
            self.assertEqual([item[0]["job_id"] for item in again], ["job-1"] * 5)
            self.assertEqual(first[0]["job_id"], "job-1")
            self.assertEqual(len(calls), 2)
            release.set()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if self.store._jobs_cache["alpha"][2][0]["job_id"] != "job-1":
                    break
                time.sleep(0.01)
            self.assertNotEqual(self.store._jobs_cache["alpha"][2][0]["job_id"], "job-1")

    def test_recent_events_come_from_the_cached_tail(self) -> None:
        self.store.has_project = lambda _project: True
        rows = [{"cursor": number, "event": "e", "task_id": "t"} for number in range(50, 101)]
        self.store._read_tail_events = lambda _project: (rows, 100)
        with mock.patch.object(web_board, "latest_change_cursor", return_value=100):
            with mock.patch.object(web_board, "iter_changes", side_effect=AssertionError):
                newer = self.store.get_project_events("alpha", since=97)
                none = self.store.get_project_events("alpha", since=100)
            with mock.patch.object(web_board, "iter_changes", return_value=iter(())) as scan:
                self.store.get_project_events("alpha", since=10)
        self.assertEqual([row["cursor"] for row in newer["events"]], [98, 99, 100])
        self.assertEqual((none["events"], none["next_cursor"]), ([], 100))
        scan.assert_called_once()

    def test_daily_dispatches_count_the_whole_history(self) -> None:
        now = 1_800_000_000.0
        items = [
            {
                "job_id": f"job-{index}",
                "model": "a" if index % 2 else "b",
                "dispatched_at": datetime.fromtimestamp(
                    now - (index % 8) * 86_400 - 60, UTC
                ).isoformat(),
            }
            for index in range(1600)
        ]
        with mock.patch(
            "continuity_plane.worker_dispatch._job_items", return_value=items
        ):
            daily = self.store._dispatch_daily("alpha", now=now)
        self.assertEqual(daily["all"], [200] * 7)
        self.assertEqual(sum(daily["a"]) + sum(daily["b"]), 1400)
        self.assertEqual(daily["b"][-1], 200)

    def test_jobs_older_than_the_limit_are_rebuilt_before_answering(self) -> None:
        with mock.patch(
            "continuity_plane.worker_dispatch.list_jobs",
            return_value={"items": [{"job_id": "job-new", "status": "completed"}]},
        ):
            self.store._jobs_cache["alpha"] = (
                None,
                time.monotonic() - web_board.JOBS_STALE_SECONDS - 1,
                [{"job_id": "job-old", "status": "running"}],
            )
            self.assertEqual(
                self.store._jobs_for_project_cached("alpha")[0]["job_id"], "job-new"
            )


if __name__ == "__main__":
    unittest.main()
