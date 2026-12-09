"""A dispatch on a large installation does bounded, repeatable work.

The fixture has the shape of a long-lived installation: thousands of cards in
one ledger, a heartbeat-grown change journal, many worker-job directories,
peer projects with live reservations and a Git worktree with a code index.
The bounds count what the dispatch path loads and spawns; they do not depend
on wall-clock time, so they hold on a loaded build host.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import agent_tools, worker_dispatch
from continuity_plane import dispatch_perf_fixture as fixture_module

_IDENTITY = (
    "CONTINUITY_ASSIGNEE",
    "CONTINUITY_CONTROLLER",
    "CONTINUITY_CONTROLLER_TOKEN",
    "CONTINUITY_TASK_ID",
    "CONTINUITY_ROLE",
    "CONTINUITY_PROJECT_ID",
    "CONTINUITY_RULES_AUDIENCE",
)


class _Meter:
    """Counts what ran under it: processes by program, JSON documents by kind."""

    def __init__(self, ledger_bytes):
        self.ledger_bytes = ledger_bytes
        self.processes = {}
        self.ledger_parses = 0
        self.code_index_loads = 0
        self.json_bytes = 0
        self.launches = 0

    def __enter__(self):
        self._loads = json.loads
        self._popen = subprocess.Popen
        self._patches = [
            mock.patch("json.loads", self._counted_loads),
            mock.patch("subprocess.Popen", self._counted_popen),
        ]
        for patcher in self._patches:
            patcher.start()
        return self

    def __exit__(self, *exc):
        for patcher in reversed(self._patches):
            patcher.stop()

    def _counted_loads(self, content, *args, **kwargs):
        if isinstance(content, (bytes, bytearray)):
            content = bytes(content).decode("utf-8", "replace")
        if isinstance(content, str):
            self.json_bytes += len(content)
            head = content[:256]
            if '"context.dispatch-ledger' in head and len(content) >= self.ledger_bytes // 2:
                self.ledger_parses += 1
            elif head.startswith('{"cache_key":"') and '"entries":[' in content[:4096]:
                self.code_index_loads += 1
        return self._loads(content, *args, **kwargs)

    def _counted_popen(self, argv, *args, **kwargs):
        if isinstance(argv, (list, tuple)) and "--run-job" in argv:
            # The supervisor would start here; the test never launches a worker.
            self.launches += 1
            return mock.Mock(pid=4242, poll=mock.Mock(return_value=0))
        program = Path(str(argv[0])).name
        if program == "git":
            rest = [part for part in argv[1:] if isinstance(part, str)]
            while rest and rest[0].startswith("-"):
                flag = rest.pop(0)
                if flag in {"-C", "-c"} and rest:
                    rest.pop(0)
            program = "git " + (rest[0] if rest else "")
        self.processes[program] = self.processes.get(program, 0) + 1
        return self._popen(argv, *args, **kwargs)

    @property
    def process_count(self):
        return sum(self.processes.values())


class DispatchWorkBoundsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.handles = fixture_module.build(
            Path(temporary.name) / "installation",
            cards=300,
            archived=200,
            journal_lines=5000,
            job_dirs=40,
            peers=2,
            code_files=60,
            index_prompt_bytes=1500,
        )
        patcher = mock.patch.dict(os.environ, cls.handles["env"])
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        for name in _IDENTITY:
            os.environ.pop(name, None)
        fixture_module.warm_code_index(cls.handles)
        cls.ledger_bytes = cls.handles["counts"]["ledger_bytes"]

    def dispatch(self, **options):
        handles = self.handles
        return worker_dispatch.dispatch(
            handles["control_root"],
            data_root=handles["data_root"],
            project_id=handles["project_id"],
            task_id=handles["task_id"],
            model=handles["model"],
            controller=handles["controller"],
            controller_token=handles["controller_token"],
            **options,
        )

    def meter(self):
        return _Meter(self.ledger_bytes)

    def test_preview_loads_the_ledger_and_the_code_index_once(self):
        with self.meter() as meter:
            plan = self.dispatch(dry_run=True)
        self.assertEqual(plan["status"], "preview")
        self.assertFalse(plan["executed"])
        # The retrieval routes still resolve the card's identifiers.
        self.assertIn("generated_function_12_0", plan["command"][-1])
        self.assertEqual(meter.ledger_parses, 1)
        self.assertEqual(meter.code_index_loads, 1)
        self.assertLessEqual(meter.processes.get("git ls-files", 0), 1)
        # One extra Git log supplies the prompt's style anchors.
        self.assertLessEqual(meter.process_count, 13)

    def test_mcp_preview_is_bounded_the_same_way(self):
        handles = self.handles
        with self.meter() as meter:
            result = agent_tools.result(
                "continuity_worker_dispatch",
                {
                    "project_id": handles["project_id"],
                    "task_id": handles["task_id"],
                    "model": handles["model"],
                    "launch": False,
                    "format": "json",
                },
            )
        self.assertFalse(result.get("isError"), result)
        self.assertEqual(result["structuredContent"]["status"], "preview")
        self.assertEqual(meter.ledger_parses, 1)
        self.assertEqual(meter.code_index_loads, 1)
        self.assertLessEqual(meter.processes.get("git ls-files", 0), 1)
        self.assertLessEqual(meter.process_count, 13)

    def test_launch_reaps_peers_without_reloading_the_ledger_per_step(self):
        with self.meter() as meter:
            plan = self.dispatch(background=True)
        self.assertTrue(plan["executed"])
        self.assertEqual(meter.launches, 1)
        # dispatch, the reload after reaping and the reservation; peers load
        # their own small ledgers, which the meter does not count here.
        self.assertLessEqual(meter.ledger_parses, 3)
        self.assertEqual(meter.code_index_loads, 1)
        self.assertLessEqual(meter.process_count, 13)


if __name__ == "__main__":
    unittest.main()
