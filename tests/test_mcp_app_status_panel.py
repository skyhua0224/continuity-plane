"""MCP Apps contract of the owner panel: the page, its resource and its tools."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from continuity_plane import answer_ui, mcp_proxy, owner_questions, status_panel
from continuity_plane.collaboration_registry import register_project
from tests.test_agent_tools import McpSession

APPS = {
    "extensions": {
        "io.modelcontextprotocol/ui": {"mimeTypes": [status_panel.STATUS_PANEL_MIME_TYPE]}
    }
}


class StatusPanelPageTests(unittest.TestCase):
    def test_page_is_one_small_file_that_loads_nothing(self) -> None:
        html = status_panel.load_panel_html()
        self.assertTrue(html.lower().startswith("<!doctype html>"))
        self.assertLessEqual(len(html.encode()), status_panel.MAX_HTML_BYTES)
        for pattern in (
            r"\bXMLHttpRequest\b",
            r"\bWebSocket\b",
            r"\bsrc\s*=\s*[\"']",
            r"<link\b",
            r"@import\b",
            r"https?://",
            r"\binnerHTML\b",
        ):
            self.assertIsNone(re.search(pattern, html, re.IGNORECASE), pattern)
        self.assertRegex(html, r"fetch\(api\.url")
        self.assertRegex(html, r"setTimeout\(tick,next\)")
        self.assertIn("S.bridgeDead", html)
        self.assertIn("refused || (!fallback && !S.data) ? 0 : 60000", html)
        self.assertNotIn("next = 30000;\n    }", html)

    def test_both_languages_name_the_same_texts(self) -> None:
        html = status_panel.load_panel_html()
        chinese, english = (
            set(re.findall(r"(?:^|,)\s*(\w+):(?=[\"{`\w(])", html[html.index(start) : html.index(end)], re.M))
            for start, end in (("const ZH = {", "const EN = {"), ("const EN = {", "const app ="))
        )
        self.assertIn("ask", chinese)
        self.assertEqual(chinese, english)

    def test_refresh_failure_note_is_rendered_without_replacing_static_data(self) -> None:
        html = status_panel.load_panel_html()
        self.assertIn("实时刷新不可用：${m}", html)
        self.assertIn("Live refresh unavailable: ${m}", html)
        self.assertIn('if (S.problem) kids.push(el("div","notice warn",S.problem))', html)
        self.assertIn("S.data = d;S.problem = \"\"", html)

    def test_refresh_401_path_completes_and_draws(self) -> None:
        node = shutil.which("node")
        self.assertIsNotNone(node)
        html = status_panel.load_panel_html()
        start = html.index("async function refresh() {")
        end = html.index("\nfunction tick()", start)
        refresh = html[start:end]
        script = f'''const S={{busy:false,dead:false,bridgeDead:true,brief:{{live_api:{{url:"http://board",token:"short"}}}},data:{{counts:{{}}}}}};
let timer=0,draws=0;
const T={{unreachable:m=>`Live refresh unavailable: ${{m}}`}};
function clearTimeout(){{}}
function setTimeout(){{throw new Error("unexpected retry for HTTP 401")}}
function language(){{}}
function draw(){{draws+=1}}
async function tool(){{throw new Error("bridge unavailable")}}
async function fetch(){{return {{ok:false,status:401}}}}
{refresh}
refresh().then(()=>{{
  if(S.busy || draws!==1 || S.problem!=="Live refresh unavailable: HTTP 401") process.exitCode=1;
}}).catch(error=>{{console.error(error);process.exitCode=1}});
'''
        result = subprocess.run([node, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)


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

    def _initialize(self, session: McpSession, **params) -> dict:
        return session.request("initialize", {"protocolVersion": "2025-06-18", **params})["result"]

    def _call(self, session: McpSession, name: str, **arguments) -> dict:
        return session.request("tools/call", {"name": name, "arguments": arguments})["result"]

    def test_tools_and_resource(self) -> None:
        register_project(self.data, project_id="alpha", control_root=self.repo)
        session = self._start_session()
        self.assertIn("resources", self._initialize(session, capabilities=APPS)["capabilities"])
        tools = {tool["name"]: tool for tool in session.request("tools/list")["result"]["tools"]}
        panel = tools["continuity_status_panel"]
        self.assertEqual(panel["_meta"]["ui"]["resourceUri"], status_panel.STATUS_PANEL_URI)
        self.assertEqual(panel["_meta"]["ui"]["visibility"], ["model", "app"])
        self.assertEqual(panel["inputSchema"]["required"], [])
        self.assertTrue(panel["annotations"]["readOnlyHint"])
        # A read-only tool runs without asking; the answer tool must make the host ask.
        self.assertTrue(tools["continuity_panel_data"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["continuity_panel_answer"]["annotations"]["readOnlyHint"])

        listed = session.request("resources/list")["result"]["resources"]
        self.assertEqual([row["uri"] for row in listed], [status_panel.STATUS_PANEL_URI, answer_ui.ANSWER_UI_URI])
        content = session.request("resources/read", {"uri": status_panel.STATUS_PANEL_URI})["result"]["contents"][0]
        self.assertEqual(content["mimeType"], status_panel.STATUS_PANEL_MIME_TYPE)
        self.assertEqual(content["text"], status_panel.load_panel_html())
        missing = session.request("resources/read", {"uri": "ui://continuity/nope.html"})
        self.assertEqual(missing["error"]["code"], -32002)

    def test_https_board_is_declared_in_resource_csp(self) -> None:
        from unittest import mock

        from continuity_plane import web_server_info

        with mock.patch.dict(os.environ, {"CONTINUITY_PANEL_HTTP_TRIAL": "0"}), \
             mock.patch.object(web_server_info, "current_url", return_value="https://board.example:9443"):
            descriptor = status_panel.resource_descriptor()
            content = status_panel.read_resource(status_panel.STATUS_PANEL_URI)["contents"][0]
        self.assertEqual(descriptor["_meta"]["ui"]["csp"]["connectDomains"], ["https://board.example:9443"])
        self.assertEqual(content["_meta"]["ui"]["csp"]["connectDomains"], ["https://board.example:9443"])
        with mock.patch.dict(os.environ, {"CONTINUITY_PANEL_HTTP_TRIAL": "0"}), \
             mock.patch.object(web_server_info, "current_url", return_value="http://192.0.2.1:8765"):
            self.assertEqual(status_panel._connect_domains(), [])

    def test_http_board_csp_is_trial_only(self) -> None:
        from unittest import mock

        from continuity_plane import web_server_info

        with mock.patch.dict(os.environ, {"CONTINUITY_PANEL_HTTP_TRIAL": "1"}), \
             mock.patch.object(web_server_info, "current_url", return_value="http://board.example:8765"):
            self.assertEqual(status_panel._connect_domains(), ["http://board.example:8765"])

    def test_live_access_requires_configured_board_origin(self) -> None:
        from unittest import mock

        from continuity_plane import agent_tools
        from continuity_plane import web_server_info

        with mock.patch.dict(os.environ, {
            "CONTINUITY_PANEL_ALLOWED_ORIGIN": "https://panel.example",
            "CONTINUITY_PANEL_HTTP_TRIAL": "0",
        }), \
             mock.patch.object(web_server_info, "current_url", return_value="https://board.example"):
            result = agent_tools._with_panel_live_access({"counts": {}}, {"project_id": "alpha", "root": self.data})
        self.assertIn("live_api", result)
        self.assertTrue(result["live_api"]["url"].startswith("https://board.example/api/owner-panel?project=alpha"))
        with mock.patch.dict(os.environ, {
            "CONTINUITY_PANEL_ALLOWED_ORIGIN": "https://panel.example",
            "CONTINUITY_PANEL_HTTP_TRIAL": "0",
        }), \
             mock.patch.object(web_server_info, "current_url", return_value="http://192.0.2.1:8765"):
            result = agent_tools._with_panel_live_access({"counts": {}}, {"project_id": "alpha", "root": self.data})
        self.assertNotIn("live_api", result)

        trial_env = {
            "CONTINUITY_PANEL_HTTP_TRIAL": "1",
            "CONTINUITY_PANEL_ALLOWED_ORIGIN": "http://panel.example",
        }
        with mock.patch.dict(os.environ, trial_env, clear=False), \
             mock.patch.object(web_server_info, "current_url", return_value="http://board.example:8765"):
            result = agent_tools._with_panel_live_access({"counts": {}}, {"project_id": "alpha", "root": self.data})
        self.assertTrue(result["live_api"]["url"].startswith("http://board.example:8765/api/owner-panel?project=alpha"))

    def test_http_trial_is_opt_in_and_allows_only_strict_http_or_null_origins(self) -> None:
        from unittest import mock

        from continuity_plane import owner_panel_live, web_server_info

        with mock.patch.dict(os.environ, {
            "CONTINUITY_PANEL_ALLOWED_ORIGIN": "http://panel.example",
            "CONTINUITY_PANEL_HTTP_TRIAL": "0",
        }, clear=False):
            self.assertIsNone(owner_panel_live.allowed_origin())
            for origin in ("null", "http://panel.example"):
                os.environ["CONTINUITY_PANEL_ALLOWED_ORIGIN"] = origin
                self.assertIsNone(owner_panel_live.allowed_origin())
            os.environ["CONTINUITY_PANEL_HTTP_TRIAL"] = "1"
            self.assertEqual(owner_panel_live.allowed_origin(), "http://panel.example")
            for invalid in (
                "ftp://panel.example",
                "http://user:pass@panel.example",
                "http://@panel.example",
                "http://:@panel.example",
                "http://:8765",
                "http://panel.example/path",
                "http://panel.example?query=yes",
                "http://panel.example#fragment",
                "http://panel.example:bad",
                "http://panel.example:99999",
                " http://panel.example",
                "http://panel.example\n",
            ):
                with self.subTest(invalid=invalid):
                    os.environ["CONTINUITY_PANEL_ALLOWED_ORIGIN"] = invalid
                    self.assertIsNone(owner_panel_live.allowed_origin())
            os.environ["CONTINUITY_PANEL_ALLOWED_ORIGIN"] = "null"
            self.assertEqual(owner_panel_live.allowed_origin(), "null")
            with mock.patch.object(web_server_info, "current_url", return_value="http://board.example:8765"):
                self.assertEqual(status_panel._connect_domains(), ["http://board.example:8765"])

    def test_model_gets_a_summary_and_the_page_gets_the_data(self) -> None:
        for project in ("alpha", "beta"):
            register_project(self.data, project_id=project, control_root=self.repo)
        asked = owner_questions.ask(
            self.data, project_id="beta", asker="agent-test", question="确认？", options=["是", "否"]
        )
        session = self._start_session()
        self._initialize(session, capabilities=APPS)
        reply = self._call(session, "continuity_status_panel")
        self.assertIn("Waiting for the owner: 1.", reply["content"][0]["text"])
        self.assertEqual(reply["structuredContent"]["counts"]["questions"], 1)
        self.assertLessEqual(len(json.dumps(reply, ensure_ascii=False).encode()), 2048)
        page = self._call(session, "continuity_panel_data", view="home")["structuredContent"]
        self.assertEqual([row["question_id"] for row in page["questions"]], [asked["question_id"]])
        page = self._call(session, "continuity_panel_data", view="home", project_id="alpha")["structuredContent"]
        self.assertEqual(page["questions"], [])
        self.assertTrue(self._call(session, "continuity_status_panel", project_id="missing")["isError"])

    def test_empty_data_root_opens_an_empty_panel(self) -> None:
        session = self._start_session()
        self._initialize(session)
        reply = self._call(session, "continuity_status_panel")
        self.assertFalse(reply.get("isError"))
        self.assertEqual(set(reply["structuredContent"]["counts"].values()), {0})

    def test_page_tools_need_a_client_that_hides_them_from_the_model(self) -> None:
        for params, offered in (
            ({}, False),
            ({"clientInfo": {"name": "some-client"}}, False),
            ({"clientInfo": {"name": "claude-code"}}, True),
            ({"capabilities": APPS}, True),
        ):
            with self.subTest(params):
                session = self._start_session()
                self._initialize(session, **params)
                names = {row["name"] for row in session.request("tools/list")["result"]["tools"]}
                self.assertIn("continuity_status_panel", names)
                for name in ("continuity_panel_data", "continuity_panel_answer"):
                    self.assertEqual(name in names, offered)
                if not offered:
                    refused = self._call(session, "continuity_panel_answer", question_id="q", answer="yes")
                    self.assertEqual(refused["structuredContent"]["failed_gate"], "apps_capability_required")

    def test_a_worker_session_never_gets_the_page_tools(self) -> None:
        self.env["CONTINUITY_ROLE"] = "worker"
        session = self._start_session()
        self._initialize(session, capabilities=APPS, clientInfo={"name": "claude-code"})
        names = {row["name"] for row in session.request("tools/list")["result"]["tools"]}
        self.assertNotIn("continuity_panel_answer", names)
        refused = self._call(session, "continuity_panel_answer", question_id="q", answer="yes")
        self.assertEqual(refused["structuredContent"]["failed_gate"], "apps_capability_required")

    def test_asking_the_owner_shows_the_panel(self) -> None:
        register_project(self.data, project_id="alpha", control_root=self.repo)
        session = self._start_session()
        self._initialize(session, capabilities=APPS)
        tools = {tool["name"]: tool for tool in session.request("tools/list")["result"]["tools"]}
        self.assertEqual(tools["continuity_ask_owner"]["_meta"]["ui"]["resourceUri"], status_panel.STATUS_PANEL_URI)
        reply = self._call(
            session, "continuity_ask_owner", project_id="alpha", assignee="agent-test",
            question="主页用哪个布局？", options=["A", "B"],
        )
        self.assertFalse(reply.get("isError"))
        asked = reply["structuredContent"]["question"]
        self.assertEqual(reply["structuredContent"]["counts"]["questions"], 1)
        self.assertIn(asked["question_id"], reply["content"][0]["text"])
        # A choice about looks without pictures gets a reminder, not a refusal.
        self.assertIn("supersedes", asked["note"])
        self.assertLessEqual(len(json.dumps(reply, ensure_ascii=False).encode()), 2048)

    def test_an_answer_given_in_chat_is_recorded(self) -> None:
        register_project(self.data, project_id="alpha", control_root=self.repo)
        asked = owner_questions.ask(
            self.data, project_id="alpha", asker="agent-test", question="合并吗？", options=["合并", "等一下"]
        )
        payload = {"hook_event_name": "UserPromptSubmit", "cwd": str(self.repo), "session_id": "s1"}
        from unittest import mock

        with mock.patch.dict(os.environ, {}, clear=False):
            for key in ("CONTINUITY_ROLE", "CONTINUITY_TASK_ID"):
                os.environ.pop(key, None)
            hint = owner_questions.chat_hint(payload, data_root=self.data)
            self.assertIn(asked["question_id"], hint)
            self.assertIn("continuity_ask_owner", hint)
            self.assertIn("answered_by=owner", hint)  # the call is refused without it
            self.assertLessEqual(len(hint.encode()), 600)
            self.assertIsNone(owner_questions.chat_hint({**payload, "hook_event_name": "SessionStart"}, data_root=self.data))
            os.environ["CONTINUITY_ROLE"] = "worker"
            self.assertIsNone(owner_questions.chat_hint(payload, data_root=self.data))

        session = self._start_session()
        self._initialize(session, capabilities=APPS)
        self.assertTrue(self._call(session, "continuity_ask_owner", project_id="alpha", question_id=asked["question_id"])["isError"])
        reply = self._call(
            session, "continuity_ask_owner", project_id="alpha", question_id=asked["question_id"], answer="合并",
            answered_by="owner",
        )
        self.assertIn("Recorded", reply["content"][0]["text"])
        self.assertEqual(reply["structuredContent"]["counts"]["questions"], 0)
        stored = owner_questions.get_question(self.data, project_id="alpha", question_id=asked["question_id"])
        self.assertEqual((stored["status"], stored["answer"], stored["answered_via"]), ("answered", "合并", "chat"))
        again = self._call(
            session, "continuity_ask_owner", project_id="alpha", question_id=asked["question_id"], answer="等一下",
            answered_by="owner",
        )
        self.assertIn("nothing changed", again["content"][0]["text"])
        self.assertIsNone(owner_questions.chat_hint(payload, data_root=self.data))

    def test_a_client_without_the_panel_gets_the_questions_as_text(self) -> None:
        register_project(self.data, project_id="alpha", control_root=self.repo)
        other_repo = self.repo.parent / "other"
        other_repo.mkdir()
        register_project(self.data, project_id="beta", control_root=other_repo)
        owner_questions.ask(self.data, project_id="alpha", asker="agent-test", question="先问的？")
        owner_questions.ask(self.data, project_id="beta", asker="agent-test", question="别的项目的秘密？")
        plain = self._start_session()
        self._initialize(plain)
        reply = self._call(
            plain, "continuity_ask_owner", project_id="alpha", assignee="agent-test",
            question="合并吗？", options=["合并", "等一下"], recommended="合并",
        )
        text = reply["content"][-1]["text"]
        self.assertIn("合并吗？", text)
        self.assertIn("合并 (recommended) / 等一下", text)
        self.assertIn("1 other question(s)", text)
        self.assertIn("cannot show the owner panel", text)
        self.assertNotIn("先问的", text)
        self.assertNotIn("别的项目", text)
        status = self._call(plain, "continuity_status_panel", project_id="alpha")
        self.assertIn("先问的？", status["content"][-1]["text"])
        self.assertNotIn("别的项目", status["content"][-1]["text"])
        from continuity_plane.owner_panel import home, text_view

        long = owner_questions.ask(self.data, project_id="alpha", asker="agent-test", question="长" * 1000)
        self.assertLessEqual(len(text_view(home(self.data), only=long["question_id"]).encode()), 3000)
        recorded = self._call(plain, "continuity_ask_owner", project_id="alpha", question_id=reply["structuredContent"]["question"]["question_id"], answer="合并")
        self.assertEqual(len(recorded["content"]), 1)

        apps = self._start_session()
        self._initialize(apps, capabilities=APPS)
        shown = self._call(apps, "continuity_ask_owner", project_id="alpha", assignee="agent-test", question="再问一个？")
        self.assertEqual(len(shown["content"]), 1)

    def test_the_prompt_hook_carries_the_reminder_and_workers_cannot_answer(self) -> None:
        from unittest import mock

        from continuity_plane.lifecycle import MAX_CONTEXT_BYTES, add_host_context

        register_project(self.data, project_id="alpha", control_root=self.repo)
        asked = owner_questions.ask(self.data, project_id="alpha", asker="agent-test", question="发布吗？")
        payload = {"hook_event_name": "UserPromptSubmit", "cwd": str(self.repo), "session_id": "s2", "prompt": "发吧"}
        with mock.patch.dict(os.environ, {"CONTINUITY_DATA_ROOT": str(self.data)}):
            for key in ("CONTINUITY_ROLE", "CONTINUITY_TASK_ID"):
                os.environ.pop(key, None)
            output = add_host_context({"continue": True}, payload, host="claude", data_root=self.data, nudge=False, updates=False)
            context = output["hookSpecificOutput"]["additionalContext"]
            self.assertIn(asked["question_id"], context)
            self.assertIn("project_id=alpha", context)
            self.assertLessEqual(len(context.encode()), MAX_CONTEXT_BYTES)
            # A broken question file costs only the reminder.
            with mock.patch.object(owner_questions, "list_questions_readonly", return_value=[{"question_id": 1}]):
                self.assertIsNone(owner_questions.chat_hint(payload, data_root=self.data))

        worker = McpSession({**self.env, "CONTINUITY_ROLE": "worker"})
        self.sessions.append(worker)
        self._initialize(worker)
        refused = self._call(worker, "continuity_ask_owner", project_id="alpha", question_id=asked["question_id"], answer="发")
        self.assertTrue(refused["isError"])
        session = self._start_session()
        self._initialize(session)
        too_long = self._call(session, "continuity_ask_owner", project_id="alpha", question_id=asked["question_id"], answer="x" * 1501)
        self.assertTrue(too_long["isError"])

    def test_a_late_chat_answer_to_an_expired_question_is_kept(self) -> None:
        import time

        register_project(self.data, project_id="alpha", control_root=self.repo)
        asked = owner_questions.ask(self.data, project_id="alpha", asker="agent-test", question="还要吗？", expires_hours=0.0001)
        other = owner_questions.ask(self.data, project_id="alpha", asker="agent-test", question="再问？", expires_hours=0.0001)
        time.sleep(1)
        owner_questions.list_questions(self.data, project_id="alpha", status=None)
        stored = owner_questions.get_question(self.data, project_id="alpha", question_id=asked["question_id"])
        self.assertEqual(stored["status"], "expired")
        late = owner_questions.answer(self.data, project_id="alpha", question_id=asked["question_id"], text="要", via="chat")
        self.assertTrue(late["accepted"])
        panel = owner_questions.answer(self.data, project_id="alpha", question_id=other["question_id"], text="要", via="panel")
        self.assertFalse(panel["accepted"])

    def test_a_question_that_points_at_a_picture_needs_the_picture(self) -> None:
        import struct
        import zlib

        register_project(self.data, project_id="alpha", control_root=self.repo)
        for text in ("工具栏按钮放哪里？（看图 1、图 2）", "Which mockup?", "见下图，行吗？", "如图所示", "上图哪个好？", "两张图选一张", "截屏里的按钮"):
            with self.assertRaisesRegex(Exception, "refers to a picture"):
                owner_questions.ask(self.data, project_id="alpha", asker="agent-test", question=text)
        with self.assertRaisesRegex(Exception, "where Continuity runs"):
            owner_questions.ask(
                self.data, project_id="alpha", asker="agent-test", question="看图 1 行吗？",
                images=[{"path": str(self.data / "missing.png"), "caption": "图 1"}],
            )
        chunk = lambda kind, body: struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        picture = self.data / "one.png"
        picture.write_bytes(
            b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00" * 65 * 64)) + chunk(b"IEND", b"")
        )
        asked = owner_questions.ask(
            self.data, project_id="alpha", asker="agent-test", question="看图 1 行吗？",
            images=[{"path": str(picture), "caption": "图 1"}],
        )
        self.assertEqual(len(asked["images"]), 1)
        # Icons are not pictures to look at.
        owner_questions.ask(self.data, project_id="alpha", asker="agent-test", question="图标用线条还是填充？")
        for text in ("要加上图标吗？", "地图用哪家？", "我试图重连，可以吗？", "构图和意图都改吗？", "上图表还是表格？"):
            owner_questions.ask(self.data, project_id="alpha", asker="agent-test", question=text)

    def test_answer_is_recorded_once_and_only_for_the_question_the_owner_saw(self) -> None:
        register_project(self.data, project_id="alpha", control_root=self.repo)
        asked = owner_questions.ask(
            self.data, project_id="alpha", asker="agent-test", question="确认？", options=["是", "否"]
        )
        session = self._start_session()
        self._initialize(session, capabilities=APPS)
        request = {"project_id": "alpha", "question_id": asked["question_id"], "question": "确认？", "answer": "是"}
        other = self._call(session, "continuity_panel_answer", **{**request, "question": "别的问题？"})
        self.assertTrue(other["isError"])
        done = self._call(session, "continuity_panel_answer", **request)["structuredContent"]
        self.assertEqual((done["accepted"], done["answer"], done["answered_via"]), (True, "是", "panel"))
        again = self._call(session, "continuity_panel_answer", **{**request, "answer": "否"})["structuredContent"]
        self.assertEqual((again["accepted"], again["answer"]), (False, "是"))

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
