"""An MCP server started with a filtered environment still knows it serves a worker."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest

from continuity_plane.worker_environment import inherit

CHILD = (
    "import json,os,sys;"
    "sys.path.insert(0, os.getcwd());"
    "from continuity_plane.worker_environment import inherit;"
    "env={k:v for k,v in os.environ.items() if not k.startswith('CONTINUITY_')};"
    "print(json.dumps(inherit(env, max_depth=1)))"
)


@unittest.skipUnless(os.path.isdir("/proc"), "needs /proc")
class InheritTest(unittest.TestCase):
    def run_child(self, extra):
        # The child sees a filtered environment (as Codex gives MCP servers),
        # while its parent (this test) holds the worker variables in /proc.
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("CONTINUITY_")}, **extra}
        # A shell between, like a wrapper, must be looked through.
        code = subprocess.run(
            [sys.executable, "-c", "import subprocess,sys; sys.exit(subprocess.run([sys.executable, '-c', "
             + repr(CHILD) + "], env={k: v for k, v in __import__('os').environ.items() "
             "if not k.startswith('CONTINUITY_')}).returncode)"],
            env=env, capture_output=True, text=True, cwd=os.getcwd(), check=True,
        )
        import json

        return json.loads(code.stdout.strip().splitlines()[-1])

    def test_worker_variables_are_adopted_and_tokens_are_not(self):
        adopted = self.run_child({
            "CONTINUITY_ROLE": "worker", "CONTINUITY_JOB_ID": "job-0123456789abcdef",
            "CONTINUITY_TASK_ID": "card", "CONTINUITY_ASSIGNEE": "worker-a",
            "CONTINUITY_CONTROLLER_TOKEN": "secret-token-value",
        })
        self.assertEqual(adopted["CONTINUITY_JOB_ID"], "job-0123456789abcdef")
        self.assertEqual(adopted["CONTINUITY_ROLE"], "worker")
        self.assertEqual(adopted["CONTINUITY_TASK_ID"], "card")
        self.assertNotIn("CONTINUITY_CONTROLLER_TOKEN", adopted)

    def test_a_server_for_another_data_root_adopts_nothing(self):
        import json

        code = (
            "import json,os,sys;"
            "sys.path.insert(0, os.getcwd());"
            "from continuity_plane.worker_environment import inherit;"
            "print(json.dumps(inherit({'CONTINUITY_DATA_ROOT': '/tmp/a-test-data-root'}, max_depth=1)))"
        )
        env = {**{k: v for k, v in os.environ.items() if not k.startswith("CONTINUITY_")},
               "CONTINUITY_ROLE": "worker", "CONTINUITY_JOB_ID": "job-0123456789abcdef",
               "CONTINUITY_DATA_ROOT": "/srv/real-data-root"}
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                             cwd=os.getcwd(), check=True).stdout
        self.assertEqual(json.loads(out.strip().splitlines()[-1]), {})

    def test_a_controller_session_adopts_nothing(self):
        self.assertEqual(self.run_child({"CONTINUITY_ROLE": "controller"}), {})

    def test_an_existing_job_id_is_kept(self):
        env = {"CONTINUITY_JOB_ID": "job-ffffffffffffffff"}
        self.assertEqual(inherit(env), {})
        self.assertEqual(env, {"CONTINUITY_JOB_ID": "job-ffffffffffffffff"})


if __name__ == "__main__":
    unittest.main()
