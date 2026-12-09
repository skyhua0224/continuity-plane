"""Diff hygiene lint: each pattern in added lines, the look-alikes, the CLI and the registered check."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import diagnostics
from continuity_plane import diff_hygiene
from continuity_plane import verification_gate as vg
from continuity_plane.cli import entrypoint

REPOSITORY = Path(__file__).resolve().parents[1]

SUMMARIZE_ORDERS = '''def summarize_orders(rows):
    total = 0
    for row in rows:
        if row.get("kind") == "order":
            total += int(row.get("amount") or 0)
    return {"kind": "orders", "total": total, "count": len(rows)}
'''

BASELINE = {
    "app/core.py": '"""Orders and refunds of the sample ledger."""\n\nRETRY_LIMIT = 3\n\n\n' + SUMMARIZE_ORDERS,
    "README.md": "# sample ledger\n",
}


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


class DiffHygieneTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base_dir = Path(temporary.name)
        self.root = self.base_dir / "repo"
        self.root.mkdir()
        self.data = self.base_dir / "data"
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "sample@example.test")
        git(self.root, "config", "user.name", "sample")
        self.base = self.write(BASELINE, "baseline")

    def write(self, files, message="change"):
        for name, text in files.items():
            location = self.root / name
            location.parent.mkdir(parents=True, exist_ok=True)
            location.write_text(text, encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)
        return git(self.root, "rev-parse", "HEAD")

    def lint(self, **options):
        options.setdefault("data_root", self.data)
        return diff_hygiene.lint(self.root, **options)

    def findings(self, result):
        return sorted(
            (item["path"], item["check_id"].split("/", 1)[1], item["line"])
            for item in result["diagnostics"]
        )

    def messages(self, result, code):
        return [
            item["message"]
            for item in result["diagnostics"]
            if item["check_id"] == f"hygiene/{code}"
        ]

    def test_python_patterns_in_added_lines_are_reported(self):
        self.write(
            {
                "app/added.py": (
                    "from app.sink import _sink, queue, read, sleep\n"
                    "\n"
                    "\n"
                    "def send(item):\n"
                    "    return _sink.send(item)\n"
                    "\n"
                    "\n"
                    "def unlooked_up_helper(value):\n"
                    "    return value - 1\n"
                    "\n"
                    "\n"
                    "def load(path):\n"
                    "    try:\n"
                    "        return read(path)\n"
                    "    except Exception:\n"
                    "        pass\n"
                    "\n"
                    "\n"
                    "def wait(seconds=10):\n"
                    "    sleep(300)\n"
                    "\n"
                    "\n"
                    "def sized(rows):\n"
                    "    # Add the rows to the queue.\n"
                    "    queue.extend(rows)\n"
                    "    wait(3600)\n"
                    "    return len(rows)\n"
                    "\n"
                    "\n"
                    "HANDLERS = [send, load, wait, sized]\n"
                ),
                "app/sink.py": (
                    "queue = []\n"
                    "\n"
                    "\n"
                    "def _sink(item):\n"
                    "    return item\n"
                    "\n"
                    "\n"
                    "def read(path):\n"
                    "    return path\n"
                    "\n"
                    "\n"
                    "def sleep(seconds):\n"
                    "    return seconds\n"
                ),
            }
        )
        result = self.lint(base=self.base)
        added = "app/added.py"
        self.assertEqual(
            self.findings(result),
            [
                (added, "forwarding-wrapper", 4),
                (added, "magic-number", 20),
                (added, "magic-number", 26),
                (added, "restating-comment", 24),
                (added, "swallowed-exception", 15),
                (added, "unused-helper", 8),
            ],
        )
        self.assertIn("_sink.send", self.messages(result, "forwarding-wrapper")[0])
        self.assertIn("unlooked_up_helper", self.messages(result, "unused-helper")[0])

    def test_near_duplicate_names_the_unchanged_original(self):
        self.write(
            {
                "app/refunds.py": SUMMARIZE_ORDERS.replace("orders", "refunds").replace(
                    "order", "refund"
                )
                + "\n\nHANDLERS = [summarize_refunds]\n"
            }
        )
        result = self.lint(base=self.base)
        duplicates = [
            item for item in result["diagnostics"] if item["check_id"] == "hygiene/near-duplicate"
        ]
        self.assertEqual(len(duplicates), 1)
        self.assertEqual((duplicates[0]["path"], duplicates[0]["line"]), ("app/refunds.py", 1))
        self.assertIn("similar to summarize_orders (app/core.py:6)", duplicates[0]["message"])
        self.assertEqual(self.messages(result, "unused-helper"), [])

    def test_each_new_copy_is_reported_once(self):
        copies = SUMMARIZE_ORDERS.replace("orders", "copies").replace("order", "copy")
        self.write(
            {
                "app/pairs.py": SUMMARIZE_ORDERS.replace("orders", "refunds").replace(
                    "order", "refund"
                )
                + "\n\n"
                + copies
                + "\n\nHANDLERS = [summarize_refunds, summarize_copies]\n"
            }
        )
        duplicates = [
            item
            for item in self.lint(base=self.base)["diagnostics"]
            if item["check_id"] == "hygiene/near-duplicate"
        ]
        self.assertEqual(sorted(item["line"] for item in duplicates), [1, 9])
        self.assertEqual(
            [item["path"] for item in duplicates], ["app/pairs.py", "app/pairs.py"]
        )

    def test_look_alikes_are_not_reported(self):
        self.write(
            {
                "app/constants.py": (
                    "TIMEOUT_SECONDS = 300\n"
                    "LIMITS = [100, 200]\n"
                    "\n"
                    "\n"
                    "class Policy:\n"
                    "    MAX_ITEMS = 500\n"
                    "    retries: int = 3\n"
                    "\n"
                    "\n"
                    "def run(timeout=300, *, retries=RETRY_LIMIT):\n"
                    "    return wait(timeout) or retries\n"
                    "\n"
                    "\n"
                    "def days(seconds):\n"
                    "    return seconds / 86400\n"
                ),
                "app/queue.py": (
                    "from pathlib import Path\n"
                    "\n"
                    "from app.sink import _sink\n"
                    "\n"
                    "RETRY_LIMIT = 3\n"
                    "\n"
                    "\n"
                    "def send(item):\n"
                    "    return _sink.send(item, retry=RETRY_LIMIT)\n"
                    "\n"
                    "\n"
                    "def lower(item):\n"
                    "    return _sink.send(item.lower())\n"
                    "\n"
                    "\n"
                    "def read(path):\n"
                    "    try:\n"
                    '        return Path(path).read_text(encoding="utf-8")\n'
                    "    except OSError:\n"
                    "        pass\n"
                    "    except Exception:  # the report is optional\n"
                    "        pass\n"
                    "    except Exception:\n"
                    "        # A fresh checkout has no report yet.\n"
                    "        pass\n"
                    "    return None\n"
                    "\n"
                    "\n"
                    "# Git refuses to merge unrelated histories, so the first commit is the base.\n"
                    "def first_commit(root):\n"
                    '    return git(root, "log", "--reverse").splitlines()[:1]\n'
                    "\n"
                    "\n"
                    "HANDLERS = [send, lower, read, first_commit]\n"
                ),
                "app/sink.py": "def _sink(item, retry=1):\n    return item\n",
                "app/decorated.py": (
                    "import functools\n"
                    "\n"
                    "\n"
                    "@functools.cache\n"
                    "def cached_lookup(key):\n"
                    "    return key.upper()\n"
                ),
                "tests/test_sample.py": (
                    "import unittest\n"
                    "\n"
                    "from app.constants import days, run\n"
                    "\n"
                    "\n"
                    "def test_run():\n"
                    "    run(300)\n"
                    "\n"
                    "\n"
                    "class Sample(unittest.TestCase):\n"
                    "    def setUp(self):\n"
                    "        self.seconds = run(86400) + days(3600)\n"
                ),
                # Two functions with one shape are expected in a test module.
                "tests/test_shape.py": SUMMARIZE_ORDERS.replace("orders", "refunds").replace(
                    "order", "refund"
                )
                + "\n\n"
                + SUMMARIZE_ORDERS
                + "\n\nSHAPES = [summarize_refunds, summarize_orders]\n",
            }
        )
        self.assertEqual(self.lint(base=self.base)["diagnostics"], [])

    def test_only_added_lines_are_reported(self):
        patterns = (
            "def leftover_helper(rows):\n"
            "    return rows[:100]\n"
            "\n"
            "\n"
            "def load(path):\n"
            "    try:\n"
            "        return open(path).read()\n"
            "    except Exception:\n"
            "        pass\n"
        )
        self.write({"app/old.py": patterns}, "patterns that are already on the base")
        base = git(self.root, "rev-parse", "HEAD")
        self.write({"app/old.py": "VERSION = 3\n" + patterns})
        self.assertEqual(self.lint(base=base)["diagnostics"], [])
        self.write({"app/new.py": "poll_interval = 900\n"})
        self.assertEqual(
            self.findings(self.lint(base=base)), [("app/new.py", "magic-number", 1)]
        )

    def test_renamed_file_reports_only_changed_lines(self):
        source = (self.root / "app/core.py").read_text(encoding="utf-8")
        (self.root / "app/core.py").rename(self.root / "app/ledger.py")
        (self.root / "app/ledger.py").write_text(
            source + "\n\nrow_cap = 900\n", encoding="utf-8"
        )
        self.write({})
        self.assertEqual(
            self.findings(self.lint(base=self.base)), [("app/ledger.py", "magic-number", 14)]
        )

    def test_working_tree_and_untracked_files_are_linted(self):
        (self.root / "app/core.py").write_text(
            (self.root / "app/core.py").read_text(encoding="utf-8") + "\n\nrow_cap = 900\n",
            encoding="utf-8",
        )
        (self.root / "app/untracked.py").write_text("poll_interval = 900\n", encoding="utf-8")
        result = self.lint(base="main")
        self.assertEqual(
            self.findings(result),
            [("app/core.py", "magic-number", 14), ("app/untracked.py", "magic-number", 1)],
        )
        self.assertEqual(result["head"], "worktree")

    def test_default_base_is_the_integration_ref_else_main(self):
        self.write({"app/poll.py": "poll_interval = 900\n"})
        # No registered project: the base is main, which is the tip itself.
        self.assertEqual(self.lint(base=None)["base"], "main")
        self.assertEqual(self.lint(base=None)["diagnostics"], [])
        context = self.data / "projects" / "sample"
        context.mkdir(parents=True)
        (context / "project-context.json").write_text(
            json.dumps({"integration": {"root": str(self.root), "ref": "refs/heads/integration"}}),
            encoding="utf-8",
        )
        git(self.root, "branch", "integration", self.base)
        result = self.lint(base=None, project_id="sample")
        self.assertEqual(result["base"], "refs/heads/integration")
        self.assertEqual(self.findings(result), [("app/poll.py", "magic-number", 1)])

    def test_c_family_token_rules(self):
        self.write(
            {
                "web/poller.ts": (
                    "const MAX_RETRIES = 300;\n"
                    "export function run(timeout = 300) {\n"
                    "  setTimeout(poll, 300);\n"
                    "  // Add the rows to the queue.\n"
                    "  queue.extend(rows);\n"
                    '  const url = "https://example.test/a//b";\n'
                    "  return wait(99);\n"
                    "}\n"
                    "setTimeout(poll, 60);\n"
                ),
                "worker/poll.go": (
                    "package worker\n"
                    "\n"
                    "import \"time\"\n"
                    "\n"
                    "const Timeout = 60 * time.Second\n"
                    "\n"
                    "func poll() {\n"
                    "\ttime.Sleep(300)\n"
                    "}\n"
                ),
                "tests/poller.spec.ts": "setTimeout(poll, 300);\n",
            }
        )
        self.assertEqual(
            self.findings(self.lint(base=self.base)),
            [
                ("web/poller.ts", "magic-number", 3),
                ("web/poller.ts", "magic-number", 9),
                ("web/poller.ts", "restating-comment", 4),
                ("worker/poll.go", "magic-number", 8),
            ],
        )

    def test_cli_text_lines_parse_and_json_counts(self):
        self.write({"app/poll.py": "poll_interval = 900\n"})
        env = {
            "CONTINUITY_DATA_ROOT": str(self.data),
            "CONTINUITY_ADOPTION_TELEMETRY": "0",
            "CONTINUITY_UPDATE_CHECK": "0",
        }
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as text:
            code = entrypoint(["lint-diff", "--root", str(self.root), "--base", self.base])
        self.assertEqual(code, 0)
        lines = text.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        parsed = diagnostics.parse_diagnostic(lines[0])
        self.assertEqual(parsed["check_id"], "hygiene/magic-number")
        self.assertEqual(parsed["severity"], "warning")
        self.assertEqual((parsed["path"], parsed["line"]), ("app/poll.py", 1))
        self.assertTrue(parsed["fix"] and parsed["why"])
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(io.StringIO()) as output:
            code = entrypoint(
                ["lint-diff", "--root", str(self.root), "--base", self.base, "--format", "json"]
            )
        self.assertEqual(code, 0)
        value = json.loads(output.getvalue())
        self.assertEqual(value["counts"], {"errors": 0, "warnings": 1, "total": 1})
        self.assertEqual(value["merge_base"], self.base)
        self.assertEqual(value["diagnostics"], [parsed])

    def test_registered_check_keeps_the_check_passing(self):
        self.write({"app/poll.py": "poll_interval = 900\n"})
        (self.root / vg.POLICY_FILE).write_text(
            "[[check]]\n"
            'id = "hygiene"\n'
            f'command = "{sys.executable} -m continuity_plane.cli lint-diff --root . --base {self.base}"\n'
            'severity = "warning"\n'
            'format = "diagnostics"\n',
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"PYTHONPATH": str(REPOSITORY)}):
            result = diagnostics.run_registered_checks(None, None, self.root, all_checks=True)
        self.assertEqual([row["status"] for row in result["checks"]], ["pass"])
        self.assertEqual(
            [(item["check_id"], item["severity"], item["line"]) for item in result["diagnostics"]],
            [("hygiene/magic-number", "warning", 1)],
        )


if __name__ == "__main__":
    unittest.main()
