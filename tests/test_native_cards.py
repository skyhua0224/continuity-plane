"""Cards for Claude Code native subagent runs, fed through the real hook entry points."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from continuity_plane import native_cards
from continuity_plane.collaboration_registry import (
    _load_ledger,
    list_changes,
    register_project,
    update_task,
)
from continuity_plane.lifecycle import handle_event

SESSION = "session-raw-4c1d"


class NativeSubagentCardTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.data = self.base / "data"
        register_project(self.data, project_id="sample", control_root=self.root)
        env = patch.dict(os.environ, {"CONTINUITY_ASSIGNEE": "controller-one"})
        env.start()
        self.addCleanup(env.stop)

    # ------------------------------------------------------------ helpers

    def hook(self, event, host="claude", **fields):
        payload = {
            "session_id": SESSION,
            "cwd": str(self.root),
            "hook_event_name": event,
            "transcript_path": str(self.base / "main.jsonl"),
            **fields,
        }
        return handle_event(payload, host=host, data_root=self.data)

    def pre(self, call_id, description="Find API endpoints", prompt="List every HTTP route.", kind="Explore", tool="Agent"):
        return self.hook(
            "PreToolUse",
            tool_name=tool,
            tool_use_id=call_id,
            tool_input={"description": description, "prompt": prompt, "subagent_type": kind},
        )

    def post(self, call_id, response, kind="Explore", tool="Agent"):
        return self.hook(
            "PostToolUse",
            tool_name=tool,
            tool_use_id=call_id,
            tool_input={"description": "Find API endpoints", "prompt": "List every HTTP route.", "subagent_type": kind},
            tool_response=response,
        )

    def stop(self, agent_id, kind="Explore", **fields):
        return self.hook("SubagentStop", agent_id=agent_id, agent_type=kind, stop_hook_active=False, **fields)

    def cards(self):
        ledger = _load_ledger(self.data, "sample")
        return {
            task["task_id"]: (task, ledger.get("task_details", {}).get(task["task_id"], {}))
            for task in ledger["tasks"]
            if task["lane_id"] == "native"
        }

    def only_card(self):
        cards = self.cards()
        self.assertEqual(len(cards), 1, list(cards))
        return next(iter(cards.values()))

    def stored_text(self):
        names = {"dispatch.json", "changes.jsonl", "project-context.json", native_cards.STATE_FILE}
        return "\n".join(
            path.read_text(encoding="utf-8")
            for path in self.data.rglob("*")
            if path.is_file() and path.name in names
        )

    # ------------------------------------------------------------ flows

    def test_foreground_run_becomes_one_unverified_card_ready_for_review(self):
        created = self.pre("toolu_fg_raw")
        self.assertEqual(created["native_card"]["status"], "native-card-open")
        task, details = self.only_card()
        self.assertEqual(task["status"], "active")
        self.assertEqual(task["title"], "Find API endpoints")
        self.assertEqual(task["mode"], "patch")
        self.assertEqual(task["assignee"], "claude-subagent:Explore")
        self.assertEqual(details["body"], "List every HTTP route.")
        self.assertEqual(details["created_by"], "controller-one")
        self.hook("SubagentStart", agent_id="agent-raw-fg", agent_type="Explore")
        held = self.stop("agent-raw-fg", last_assistant_message="Closing words only.")
        self.assertEqual(held["native_card"]["status"], "native-stop-held")
        done = self.post(
            "toolu_fg_raw",
            {
                "status": "completed",
                "agentId": "agent-raw-fg",
                "content": [{"type": "text", "text": "Found 12 endpoints in three modules."}],
                "totalTokens": 1200,
            },
        )
        self.assertNotIn("native_card", done)  # PostToolUse keeps its ordinary flow
        task, details = self.only_card()
        self.assertEqual(task["status"], "ready-for-review")
        self.assertIn("Found 12 endpoints", details["report"]["text"])
        self.assertIn(native_cards.UNVERIFIED_REASON, details["report"]["text"])
        self.assertEqual(task["verification"], "unverified: " + native_cards.UNVERIFIED_REASON)
        origin = details["origin"]
        self.assertEqual(origin["kind"], "native-subagent")
        self.assertEqual(origin["verification"], "unverified")
        self.assertEqual(origin["correlation"], "tool-response-agent-id")
        self.assertEqual(origin["finished_via"], "tool-response")
        stored = self.stored_text()
        for raw in (SESSION, "toolu_fg_raw", "agent-raw-fg", "Closing words only."):
            self.assertNotIn(raw, stored)

    def test_background_run_finishes_on_subagent_stop_from_transcript_tail(self):
        self.pre("toolu_bg", description="Audit the parser", kind="general-purpose")
        launched = self.post(
            "toolu_bg",
            {"status": "async_launched", "agentId": "agent-bg", "description": "Audit the parser", "outputFile": "/tmp/x"},
            kind="general-purpose",
        )
        self.assertIsInstance(launched, dict)
        task, _ = self.only_card()
        self.assertEqual(task["status"], "active")
        transcript = self.base / "agent-bg.jsonl"
        rows = [
            {"type": "user", "message": {"role": "user", "content": "go"}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Parser audit: two issues."}]}},
            {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Read"}]}},
        ]
        transcript.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        result = self.stop("agent-bg", kind="general-purpose", agent_transcript_path=str(transcript))
        self.assertEqual(result["native_card"]["status"], "native-card-ready-for-review")
        task, details = self.only_card()
        self.assertEqual(task["status"], "ready-for-review")
        self.assertEqual(task["assignee"], "claude-subagent:general-purpose")
        self.assertIn("Parser audit: two issues.", details["report"]["text"])
        self.assertEqual(details["origin"]["finished_via"], "subagent-stop")

    def test_duplicate_and_repeated_events_keep_one_card(self):
        for _ in range(2):
            self.pre("toolu_dup")
        for _ in range(2):
            self.post("toolu_dup", {"status": "async_launched", "agentId": "agent-dup"})
        first = self.stop("agent-dup", last_assistant_message="Answer one.")
        again = self.stop("agent-dup", last_assistant_message="Answer two.")
        late = self.post("toolu_dup", {"status": "completed", "agentId": "agent-dup", "content": "late"})
        self.assertEqual(first["native_card"]["status"], "native-card-ready-for-review")
        self.assertEqual(again["native_card"]["status"], "native-card-duplicate")
        self.assertIsInstance(late, dict)
        task, details = self.only_card()
        self.assertEqual(task["status"], "ready-for-review")
        self.assertIn("Answer one.", details["report"]["text"])
        self.assertNotIn("Answer two.", details["report"]["text"])
        added = [c for c in list_changes(self.data, project_id="sample")["changes"] if c["event"] == "task.added"]
        self.assertEqual(len(added), 1)

    def test_post_only_install_and_legacy_task_tool_still_record(self):
        self.post(
            "toolu_legacy",
            {"status": "completed", "agentId": "agent-legacy", "content": [{"type": "text", "text": "Done."}]},
            tool="Task",
        )
        task, details = self.only_card()
        self.assertEqual(task["status"], "ready-for-review")
        self.assertEqual(details["origin"]["tool"], "Task")

    def test_handback_report_is_preferred_over_closing_text(self):
        self.pre("toolu_hb")
        self.hook("PostToolUse", tool_name="SubagentHandback", agent_id="agent-hb", agent_type="Explore",
                  tool_use_id="toolu_inner", tool_input={"message": "Full handed-back report."}, tool_response={})
        self.stop("agent-hb", last_assistant_message="Bye.")
        self.post("toolu_hb", {"status": "completed", "agentId": "agent-hb", "content": "Report handed back."})
        _, details = self.only_card()
        self.assertIn("Full handed-back report.", details["report"]["text"])
        self.assertEqual(details["origin"]["finished_via"], "subagent-handback")

    def test_failed_call_blocks_the_card(self):
        self.pre("toolu_fail")
        result = self.hook(
            "PostToolUseFailure",
            tool_name="Agent",
            tool_use_id="toolu_fail",
            tool_input={"description": "x", "prompt": "y", "subagent_type": "Explore"},
            error="Agent type not found",
        )
        self.assertEqual(result["native_card"]["status"], "native-card-blocked")
        task, _ = self.only_card()
        self.assertEqual(task["status"], "blocked")
        self.assertIn("Agent type not found", task["blocked_reason"])

    def test_stop_without_a_card_creates_nothing(self):
        result = self.stop("internal-agent", kind="", last_assistant_message="Suggestion text")
        self.assertEqual(result["native_card"]["status"], "native-stop-without-card")
        self.assertEqual(self.cards(), {})
        self.assertNotIn("Suggestion text", self.stored_text())

    def test_unbound_background_launch_is_matched_best_effort_by_type(self):
        self.pre("toolu_nb", kind="Plan")
        self.post("toolu_nb", {"status": "async_launched"}, kind="Plan")
        result = self.stop("agent-nb", kind="Plan", last_assistant_message="Plan ready.")
        self.assertEqual(result["native_card"]["status"], "native-card-ready-for-review")
        _, details = self.only_card()
        self.assertEqual(details["origin"]["correlation"], "best-effort-type-and-order")

    def test_switch_off_creates_no_cards(self):
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.root)], check=True)
        subprocess.run(
            ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
             "commit", "-q", "--allow-empty", "-m", "init"],
            check=True,
        )
        from continuity_plane.cli import main

        out = io.StringIO()
        with redirect_stdout(out):
            code = main([
                "collaboration", "context-set", "--project-id", "sample", "--data-root", str(self.data),
                "--root", str(self.root), "--integration-root", str(self.root), "--native-subagent-cards", "off",
            ])
        self.assertEqual(code, 0, out.getvalue())
        self.assertFalse(native_cards.setting(self.data, "sample")["enabled"])
        result = self.pre("toolu_off")
        self.assertEqual(result["native_card"]["status"], "native-cards-disabled")
        self.assertEqual(self.cards(), {})

    def test_rate_guard_caps_cards_per_session_hour(self):
        statuses = [self.pre("toolu_rate_" + str(i))["native_card"]["status"] for i in range(native_cards.RATE_LIMIT + 2)]
        self.assertEqual(statuses.count("native-card-open"), native_cards.RATE_LIMIT)
        self.assertEqual(statuses[-2:], ["native-card-rate-limited"] * 2)
        self.assertEqual(len(self.cards()), native_cards.RATE_LIMIT)
        limited = [c for c in list_changes(self.data, project_id="sample")["changes"] if c["event"] == "native-card.rate-limited"]
        self.assertEqual(len(limited), 1)

    def test_bridge_local_side_and_other_clients_make_no_cards(self):
        bridged = self.hook("PreToolUse", host="claude-bridge", tool_name="Agent", tool_use_id="t", tool_input={})
        self.assertEqual(bridged["native_card"]["status"], "native-card-host-skipped")
        codex = self.hook("PreToolUse", host="codex", tool_name="Agent", tool_use_id="t2", tool_input={})
        self.assertNotIn("native_card", codex)
        self.assertEqual(self.cards(), {})

    def test_enforced_gate_names_the_card_unverified_on_completion(self):
        self.pre("toolu_gate")
        self.post("toolu_gate", {"status": "completed", "agentId": "agent-gate", "content": "ok"})
        task, _ = self.only_card()
        update_task(self.data, project_id="sample", task_id=task["task_id"], status="completed", actor="controller-one")
        _, details = self.only_card()
        self.assertEqual(details["completion_gate"]["outcome"], "would-refuse")
        self.assertEqual(details["completion_gate"]["gaps"], [native_cards.UNVERIFIED_REASON])

    # ------------------------------------------------------------ bridge

    def test_ssh_bridge_forwards_bounded_record_and_remote_creates_card(self):
        from continuity_plane import remote_hook

        local_root = self.base / "client-checkout"
        local_root.mkdir()
        sent = []

        def runner(argv, input=None, **kwargs):
            sent.append(json.loads(input))
            stdin = type("Stdin", (), {"buffer": io.BytesIO(input.encode("utf-8"))})()
            out = io.StringIO()
            with patch.object(remote_hook.sys, "stdin", stdin), redirect_stdout(out):
                remote_hook.receive_main()
            return subprocess.CompletedProcess(argv, 0, out.getvalue(), "")

        config = {
            "host": "state-host",
            "local_data_root": str(self.base / "client-state"),
            "mappings": [{"local_root": str(local_root), "remote_root": str(self.root)}],
        }
        transcript = self.base / "agent-remote.jsonl"
        transcript.write_text(
            json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Remote answer."}]}}) + "\n",
            encoding="utf-8",
        )
        base = {"session_id": SESSION, "cwd": str(local_root)}
        tool_input = {"description": "Bridge task", "prompt": "P" * 9000, "subagent_type": "Explore"}
        events = [
            {**base, "hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_use_id": "toolu_r", "tool_input": tool_input},
            {**base, "hook_event_name": "PostToolUse", "tool_name": "Agent", "tool_use_id": "toolu_r", "tool_input": tool_input,
             "tool_response": {"status": "async_launched", "agentId": "agent-r"}},
            {**base, "hook_event_name": "PostToolUse", "tool_name": "Agent", "tool_use_id": "toolu_r", "tool_input": tool_input,
             "tool_response": {"status": "async_launched", "agentId": "agent-r"}},
            {**base, "hook_event_name": "SubagentStop", "agent_id": "agent-r", "agent_type": "Explore",
             "agent_transcript_path": str(transcript)},
        ]
        with patch.dict(os.environ, {"CONTINUITY_DATA_ROOT": str(self.data), "CONTINUITY_ASSIGNEE": "controller-one"}):
            for payload in events:
                remote_hook.forward(payload, config, runner=runner)
        self.assertEqual(len(sent), 4)  # the repeated PostToolUse is not coalesced away
        for message in sent:
            self.assertNotIn("agent_transcript_path", message)
            self.assertNotIn("tool_input", message)
            self.assertLessEqual(len(json.dumps(message).encode("utf-8")), 16384)
        self.assertEqual(sent[-1]["native_subagent"]["summary"], "Remote answer.")
        task, details = self.only_card()
        self.assertEqual(task["status"], "ready-for-review")
        self.assertEqual(task["title"], "Bridge task")
        self.assertIn("Remote answer.", details["report"]["text"])
        self.assertLessEqual(len(details["body"].encode("utf-8")), native_cards.BODY_LIMIT + 64)

    def test_bridge_withholds_answers_without_agent_call_or_when_opted_out(self):
        from continuity_plane import remote_hook

        local_root = self.base / "client-checkout"
        local_root.mkdir()
        sent = []

        def runner(argv, input=None, **kwargs):
            sent.append(json.loads(input))
            return subprocess.CompletedProcess(argv, 0, '{"continue": true}', "")

        def config(**extra):
            return {
                "host": "state-host",
                "local_data_root": str(self.base / "client-state"),
                "mappings": [{"local_root": str(local_root), "remote_root": str(self.root), **extra}],
            }

        stop = {"session_id": SESSION, "cwd": str(local_root), "hook_event_name": "SubagentStop",
                "agent_id": "a", "agent_type": "", "last_assistant_message": "INTERNAL_TEXT"}
        call = {"session_id": SESSION, "cwd": str(local_root), "hook_event_name": "PreToolUse",
                "tool_name": "Agent", "tool_use_id": "t", "tool_input": {"description": "d", "prompt": "p"}}
        remote_hook.forward(stop, config(), runner=runner)
        remote_hook.forward(call, config(forward_subagent_answers=False), runner=runner)
        remote_hook.forward(stop, config(forward_subagent_answers=False), runner=runner)
        remote_hook.forward(stop, config(), runner=runner)
        self.assertNotIn("native_subagent", sent[0])
        self.assertEqual(sent[1]["native_subagent"]["description"], "d")
        self.assertNotIn("summary", sent[2]["native_subagent"])
        self.assertEqual(sent[3]["native_subagent"]["summary"], "INTERNAL_TEXT")

    def test_profile_installer_adds_agent_hooks_once(self):
        from continuity_plane.remote_hook import install_profile

        profile = self.base / "profile"
        profile.mkdir()
        executable = self.base / "continuity-remote-hook"
        executable.write_text("#!/bin/sh\n", encoding="utf-8")
        config = self.base / "bridge.json"
        config.write_text(json.dumps({"host": "state-host", "mappings": []}), encoding="utf-8")
        install_profile(profile, config, executable)
        self.assertFalse(install_profile(profile, config, executable)["changed"])
        hooks = json.loads((profile / "settings.json").read_text(encoding="utf-8"))["hooks"]
        for event, matcher in (("PreToolUse", "Agent|Task"), ("PostToolUseFailure", "Agent|Task"),
                               ("PostToolUse", ""), ("SubagentStop", "")):
            self.assertEqual([entry["matcher"] for entry in hooks[event]], [matcher], event)


if __name__ == "__main__":
    unittest.main()
