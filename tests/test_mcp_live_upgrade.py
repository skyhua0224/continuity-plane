"""An MCP server replaces itself with changed code without dropping the session."""

from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent.parent / "continuity_plane"


@unittest.skipUnless(os.name == "posix", "in-place replacement is POSIX only")
class LiveUpgradeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.copy = self.tmp / "site" / "continuity_plane"
        shutil.copytree(PACKAGE, self.copy, ignore=shutil.ignore_patterns("__pycache__"))
        self.env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("CONTINUITY_")},
            "PYTHONPATH": str(self.copy.parent),
            "CONTINUITY_DATA_ROOT": str(self.tmp / "data"),
        }

    def start(self, module):
        process = subprocess.Popen(
            [sys.executable, "-P", "-c", f"import sys; from continuity_plane.{module} import main; sys.exit(main())"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=self.env, cwd=self.tmp,
        )
        self.addCleanup(lambda: (process.kill(), process.wait(), process.stdin.close(), process.stdout.close()))
        return process

    def send(self, process, *messages):
        process.stdin.write("".join(json.dumps(m) + "\n" for m in messages).encode())
        process.stdin.flush()

    def read(self, process, count, timeout=60):
        out, deadline = [], time.monotonic() + timeout
        while len(out) < count and time.monotonic() < deadline:
            ready, _, _ = select.select([process.stdout], [], [], 1)
            if ready:
                line = process.stdout.readline()
                if not line:
                    break
                out.append(json.loads(line))
        return out

    def change_code(self):
        target = self.copy / "release_version.py"
        target.write_text(target.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")

    def check(self, module):
        process = self.start(module)
        self.send(process, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}}},
                  {"jsonrpc": "2.0", "method": "notifications/initialized"})
        init = self.read(process, 1)[0]
        self.assertTrue(init["result"]["capabilities"]["tools"]["listChanged"])
        self.send(process, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        before = self.read(process, 1)[0]["result"]["tools"]
        pid = process.pid
        self.change_code()
        # Two requests in one write: the second sits in the buffer during the exec.
        self.send(process, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
                  {"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
        replies = self.read(process, 3)
        self.assertEqual(replies[0].get("method"), "notifications/tools/list_changed", replies)
        self.assertEqual([r.get("id") for r in replies[1:]], [3, 4])
        self.assertEqual([t["name"] for t in replies[1]["result"]["tools"]], [t["name"] for t in before])
        self.assertIsNone(process.poll(), "the session must stay connected")
        self.assertEqual(process.pid, pid)

    def test_the_main_server_upgrades_in_place(self):
        self.check("codex_mcp_server")

    def test_the_search_server_upgrades_in_place(self):
        self.check("context_mcp_server")


if __name__ == "__main__":
    unittest.main()
