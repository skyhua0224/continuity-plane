"""After a controller changes Continuity state, MCP replies carry a link to the running web board."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import agent_tools, web_server_info
from continuity_plane.collaboration_registry import register_project
from continuity_plane.supervisor import _process_identity


class BoardLinkTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name) / "data"
        root = Path(temp.name) / "repo"
        root.mkdir()
        register_project(self.data, project_id="sample", control_root=root)
        env = {k: v for k, v in os.environ.items() if not k.startswith("CONTINUITY_")}
        env["CONTINUITY_DATA_ROOT"] = str(self.data)
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self):
        web_server_info.write_server_info(self.data, "http://board.example.test:8765/", pid=os.getpid(),
                                          pid_identity=_process_identity(os.getpid()))

    def add(self, task_id="card"):
        return agent_tools.handle("continuity_task_add", {
            "project_id": "sample", "task_id": task_id, "title": "Card", "body": "Do it"})

    def test_a_state_change_carries_a_deep_link(self):
        self.serve()
        value = self.add()
        self.assertEqual(value["board_link"]["url"], "http://board.example.test:8765/#/projects/sample/cards/card")
        self.assertIn("查看看板", value["board_link"]["instruction"])

    def test_the_reply_text_the_model_reads_ends_with_the_link(self):
        self.serve()
        self.add()
        reply = agent_tools.result("continuity_task_update", {
            "project_id": "sample", "task_id": "card", "next_action": "Review"})
        text = reply["content"][0]["text"]
        self.assertTrue(text.rstrip().splitlines()[-1].startswith(
            "Board: http://board.example.test:8765/#/projects/sample/cards/card"), text)
        self.assertIn("End your reply to the user with this link", text)
        shown = agent_tools.result("continuity_task_show", {"project_id": "sample", "task_id": "card"})
        self.assertNotIn("Board:", shown["content"][0]["text"])

    def test_the_owner_can_turn_the_link_off(self):
        self.serve()
        settings = self.data / "owner-panel-settings.json"
        settings.write_text('{"reply_link": false}', encoding="utf-8")
        self.assertNotIn("board_link", self.add())
        reply = agent_tools.result("continuity_task_update", {
            "project_id": "sample", "task_id": "card", "next_action": "Review"})
        self.assertNotIn("Board:", reply["content"][0]["text"])
        for text in ('{"reply_link": true}', "{}", "not json"):
            settings.write_text(text, encoding="utf-8")
            self.assertIn("board_link", self.add("card-" + str(len(text))), text)

    def test_no_link_without_a_running_board(self):
        self.assertNotIn("board_link", self.add())
        web_server_info.write_server_info(self.data, "http://board.example.test:8765", pid=2 ** 22 - 1,
                                          pid_identity="gone")
        self.assertNotIn("board_link", self.add("other"))

    def test_reads_previews_and_workers_get_no_link(self):
        self.serve()
        self.add()
        shown = agent_tools.handle("continuity_task_show", {"project_id": "sample", "task_id": "card"})
        self.assertNotIn("board_link", shown)
        with mock.patch.dict(os.environ, {"CONTINUITY_ROLE": "worker", "CONTINUITY_JOB_ID": "job-0000000000000000"}):
            self.assertNotIn("board_link", agent_tools.handle(
                "continuity_task_update", {"project_id": "sample", "task_id": "card", "next_action": "Go"}))


if __name__ == "__main__":
    unittest.main()
