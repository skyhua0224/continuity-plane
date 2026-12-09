"""What workers read: the reads kept on a job's trace, stored with its usage, and aggregated.

A shell command names a file by its program (cat, sed -n, head, tail, rg,
git show ...); any other program may name a path in a commit message, a
redirection or a test run, which is not a read. agy and Claude report their
editor reads and skill loads directly. The summary is stored next to usage,
rescanned once for jobs that store none, and aggregated per rule, document,
skill and Continuity tool, with never-opened flags.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from continuity_plane import job_trace, rule_usage
from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import project_data_dir, register_project
from continuity_plane.planning_api import OPERATIONS, READ_ACTIONS, execute, render
from continuity_plane.rules_delivery import put_rule
from continuity_plane.rules_governance import _all_rules
from continuity_plane.worker_dispatch import configure, usage_report

try:
    from tests.test_dispatch_empty_round_guard import EmptyRoundGuardBase
    from tests.test_job_trace import CODEX_USAGE, command, printer, stored_usage, stream
except ImportError:  # run from the tests directory
    from test_dispatch_empty_round_guard import EmptyRoundGuardBase
    from test_job_trace import CODEX_USAGE, command, printer, stored_usage, stream

DIGEST = "a" * 64
BRACED = "$" + "{F}"
READ = "read"
SEARCH = "search"


def agy_step(index, name, parameters, output="ok", state="DONE"):
    """A finished agy tool step."""
    return {
        "event": "step_update",
        "step_update": {
            "conversation_id": "conversation-1",
            "step_index": index,
            "state": state,
            "step_type": "tool",
            "tool_name": name,
            "tool_info": {"name": name, "parameters": parameters, "output": output},
        },
    }


def claude_call(identity, name, arguments):
    """A Claude tool call and its result."""
    return [
        {
            "type": "assistant",
            "message": {
                "id": f"message-{identity}",
                "content": [
                    {"type": "tool_use", "id": f"tool-{identity}", "name": name, "input": arguments}
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": f"tool-{identity}", "content": "ok"}]
            },
        },
    ]


def mcp(index, tool, arguments=None, server="continuity"):
    """A finished Codex MCP tool call."""
    return {
        "type": "item.completed",
        "item": {
            "id": f"item_{index}",
            "type": "mcp_tool_call",
            "server": server,
            "tool": tool,
            "arguments": arguments or {},
            "status": "completed",
        },
    }


def run(*argv):
    """(exit code, stdout, stderr) of one CLI call."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = entrypoint(list(argv))
        except SystemExit as stopped:  # argparse's own errors
            code = stopped.code
    return code, out.getvalue().strip(), err.getvalue().strip()


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.email=t@example.test", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()


class ShellReadTests(unittest.TestCase):
    """Each read form names its file; a path that is not read is left out."""

    def test_each_read_form_names_its_file(self):
        cases = {
            "cat docs/a.md": [("docs/a.md", READ)],
            "cat README LICENSE Makefile": [("README", READ), ("LICENSE", READ), ("Makefile", READ)],
            "/usr/bin/zsh -lc 'sed -n 1,80p docs/policies/x.md; head -n 50 AGENTS.md'": [
                ("docs/policies/x.md", READ),
                ("AGENTS.md", READ),
            ],
            "sed -E 's/a/b/' docs/a.md": [("docs/a.md", READ)],
            "sed -n -e 's/a/b/p' docs/a.md": [("docs/a.md", READ)],
            "sed -n -f commands.sed docs/a.md": [("docs/a.md", READ)],
            "head -20 docs/a.md": [("docs/a.md", READ)],
            "head -c 1K docs/a.md docs/b.md": [("docs/a.md", READ), ("docs/b.md", READ)],
            "tail -n +5 docs/a.md": [("docs/a.md", READ)],
            "tail -f /var/log/app.log": [("/var/log/app.log", READ)],
            "less +F docs/a.md": [("docs/a.md", READ)],
            "less -N docs/a.md": [("docs/a.md", READ)],
            "more STATUS.md": [("STATUS.md", READ)],
            "nl -ba CLAUDE.md": [("CLAUDE.md", READ)],
            "awk -F: '$1 > 2' docs/a.tsv": [("docs/a.tsv", READ)],
            "rg -n 'pattern' docs/a.md docs/b.md": [("docs/a.md", SEARCH), ("docs/b.md", SEARCH)],
            "rg -t rust -A 3 pattern docs/a.rs": [("docs/a.rs", SEARCH)],
            "rg pattern -- docs/a.md": [("docs/a.md", SEARCH)],
            "rg -e pat1 -e pat2 --glob '*.md' docs/a.md": [("docs/a.md", SEARCH)],
            "grep -rn --include='*.py' pattern src/a.py": [("src/a.py", SEARCH)],
            "grep --color=always -c pat docs/a.md": [("docs/a.md", SEARCH)],
            "grep -f patterns.txt docs/a.md": [("docs/a.md", SEARCH)],
            "git show HEAD:docs/a.md": [("docs/a.md", READ)],
            "git -C /repos/sample show abc123:docs/a.md": [("docs/a.md", READ)],
            "git -c core.x=1 --no-pager show HEAD:docs/a.md": [("docs/a.md", READ)],
            "git cat-file -p HEAD:docs/a.md": [("docs/a.md", READ)],
            "git cat-file blob HEAD:docs/a.md": [("docs/a.md", READ)],
            "git grep -n pattern -- docs/a.md": [("docs/a.md", SEARCH)],
            "cd /repos/sample && sed -n 1,5p docs/a.md": [("/repos/sample/docs/a.md", READ)],
            "cd docs && cat a.md": [("docs/a.md", READ)],
            "cd /repos/sample && (cd sub && cat x.md); cat top.md": [
                ("/repos/sample/sub/x.md", READ),
                ("/repos/sample/top.md", READ),
            ],
            "timeout 30 head -n 5 docs/a.md": [("docs/a.md", READ)],
            "nice -n 10 cat docs/a.md": [("docs/a.md", READ)],
            "env FOO=1 cat docs/a.md": [("docs/a.md", READ)],
            "sudo -u user cat docs/a.md": [("docs/a.md", READ)],
            "flock /tmp/lock -c 'cat docs/a.md'": [("docs/a.md", READ)],
            "bash -c 'cat docs/a.md'": [("docs/a.md", READ)],
            "bash -lc \"cd x && cat y.md\"": [("x/y.md", READ)],
            "ssh host 'cat /etc/app.conf'": [("/etc/app.conf", READ)],
            "F=docs/a.md; sed -n 1,5p $F; cat " + BRACED: [("docs/a.md", READ), ("docs/a.md", READ)],
            "ROOT=/repos/sample; cat $ROOT/docs/a.md": [("/repos/sample/docs/a.md", READ)],
            "cd docs && cat $PWD/a.md": [("docs/a.md", READ)],
            "cat < docs/a.md": [("docs/a.md", READ)],
            "(cat docs/a.md); { cat docs/b.md; }": [("docs/a.md", READ), ("docs/b.md", READ)],
            "cat docs/a.md | tee out.txt | tail -n 3": [("docs/a.md", READ)],
            "cat 'docs/my file.md'": [("docs/my file.md", READ)],
            "cat docs/a.md # see docs/b.md": [("docs/a.md", READ)],
            "# docs/a.md is not a command\ncat docs/c.md": [("docs/c.md", READ)],
            "cat <<'EOF'\ndocs/x.md in the body\nEOF\ncat docs/c.md": [("docs/c.md", READ)],
            "cat ~/.codex/skills/demo-skill/SKILL.md": [("~/.codex/skills/demo-skill/SKILL.md", READ)],
            "cat $HOME/.codex/skills/demo-skill/SKILL.md": [
                ("$HOME/.codex/skills/demo-skill/SKILL.md", READ)
            ],
            "cd sub && git show HEAD:./docs/a.md": [("sub/docs/a.md", READ)],
            "cat -- -weird.md": [("-weird.md", READ)],
            "continuity rules attachment --project-id demo --scope project --sha256 " + DIGEST: [
                (DIGEST, "attachment")
            ],
            "continuity --root /x rules --project-id p attachment --sha256=" + DIGEST.upper(): [
                (DIGEST, "attachment")
            ],
        }
        for text, expected in cases.items():
            with self.subTest(command=text):
                self.assertEqual(job_trace.shell_reads(text), expected)

    def test_a_path_that_is_not_read_is_left_out(self):
        for text in (
            'git commit -m "fix docs/a.md"',
            "git commit -m 'fix: docs/a.md' -- docs/b.md",
            "git add docs/a.md",
            "git log --oneline -- docs/a.md",
            "git diff -- docs/a.md",
            "git checkout -- docs/a.md",
            "git ls-files docs/a.md",
            "git cat-file -e HEAD:docs/a.md",
            "git cat-file -t HEAD:docs/a.md",
            "git show --stat HEAD",
            "git show HEAD -- docs/a.md",
            "git show HEAD:docs",
            "echo fix > docs/a.md",
            "tee docs/a.md",
            "sed -i 's/a/b/' docs/a.md",
            "sed -n 's/a/b/' docs/a.md",  # -n without a print command shows nothing
            "python3 -c \"print(open('docs/a.md').read())\"",
            "pytest tests/test_a.py",
            "python3 scripts/run.py docs/a.md",
            "ls docs/a.md",
            "wc -l docs/a.md",
            "diff a.md b.md",
            "cp docs/a.md /tmp/x.md",
            "rg pattern",  # no explicit path
            "rg pattern src/",  # a directory
            "grep -rn pattern .",
            "rg --files -g '*.md' docs/",
            "find . -name '*.md' | xargs grep -l pattern",  # the paths come from find
            "cat docs/*.md",  # a pattern the shell expands
            "cat docs/{a,b}.md",
            "cat <<< docs/a.md",
            "cat docs/sub",  # a directory has no extension
            "cat 3.5",
            "cat -",
            "head -n 50.md x",  # the value of -n
            "echo 'see docs/a.md' | cat",
            "export NOTE=docs/a.md",
            "cd /x && cat $UNSET/a.md",  # a variable nothing assigned
            'cat "$F"',
            "apply_patch <<'PATCH'\n*** Begin Patch\n*** Update File: docs/a.md\n-x\n+y\n*** End Patch\nPATCH",
            "git commit -m \"docs/a.md: $(cat docs/b.md)\"",
        ):
            with self.subTest(command=text):
                self.assertEqual(job_trace.shell_reads(text), [])

    def test_the_written_side_and_the_pattern_are_not_reads(self):
        self.assertEqual(job_trace.shell_reads("cat docs/a.md > docs/b.md"), [("docs/a.md", READ)])
        self.assertEqual(
            job_trace.shell_reads("cat docs/a.md | tee docs/b.md"), [("docs/a.md", READ)]
        )
        self.assertEqual(job_trace.shell_reads("rg foo.md docs/a.md"), [("docs/a.md", SEARCH)])
        self.assertEqual(job_trace.shell_reads("grep count.json file.log"), [("file.log", SEARCH)])

    def test_a_command_the_reader_cannot_handle_never_fails_the_job(self):
        reads = job_trace.Reads()
        broken = job_trace.shell_reads
        job_trace.shell_reads = lambda text: iter(42)  # a raising stand-in
        try:
            reads.command("cat docs/a.md")
        finally:
            job_trace.shell_reads = broken
        self.assertEqual((reads.reads, reads.commands), (0, 0))


class TraceReadsTests(unittest.TestCase):
    """The adapters' own reads and calls, the stored summary and its bounds."""

    def read(self, *rows):
        trace = job_trace.Trace()
        for line in stream(*rows).encode("utf-8").splitlines(keepends=True):
            trace.feed_bytes(line)
        trace.finish()
        return trace

    def test_agy_reports_its_editor_reads_and_mcp_calls(self):
        trace = self.read(
            {"event": "init", "conversation_id": "conversation-1"},
            agy_step(0, "read_file", {"Path": "/work/repo/docs/a.md", "StartLine": 1, "EndLine": 5}),
            agy_step(1, "read_file", {"Path": "~/.gemini/config/plugins/x/skills/continuity-plane/SKILL.md"}),
            agy_step(
                2,
                "call_mcp_tool",
                {"ServerName": "project_continuity", "ToolName": "continuity_start", "Arguments": {"project_id": "p"}},
            ),
            agy_step(3, "mcp_agy-fast_fast_batch_search", {"queries": []}),
            agy_step(4, "edit_file", {"Path": "/work/repo/src/a.py"}),
            {"event": "result", "result": {"conversation_id": "conversation-1", "status": "SUCCESS"}},
        )
        self.assertEqual((trace.reads.reads, trace.reads.editor, trace.reads.commands), (2, 2, 0))
        self.assertEqual(trace.reads.tools, {"continuity_start": 1})
        self.assertEqual(trace.reads.skills, {"continuity-plane": 1})
        self.assertEqual(
            sorted(trace.reads.paths),
            sorted(["/work/repo/docs/a.md", "~/.gemini/config/plugins/x/skills/continuity-plane/SKILL.md"]),
        )
        # An edit is still a change and every call still counts as a tool call.
        self.assertEqual((trace.changes, trace.calls), (1, 5))

    def test_claude_reports_its_reads_its_greps_and_its_skills(self):
        trace = self.read(
            {"type": "system", "subtype": "init"},
            *claude_call(1, "Read", {"file_path": "/work/repo/MASTER.md"}),
            *claude_call(2, "Grep", {"pattern": "x", "path": "/work/repo/docs/a.md"}),
            *claude_call(3, "Grep", {"pattern": "x", "path": "/work/repo/docs"}),  # a directory
            *claude_call(4, "Skill", {"skill": "demo-skill"}),
            *claude_call(5, "mcp__continuity__continuity_plan", {"action": "rules.usage"}),
        )
        self.assertEqual(trace.reads.paths, {"/work/repo/MASTER.md": 1, "/work/repo/docs/a.md": 1})
        self.assertEqual((trace.reads.searches, trace.reads.editor), (1, 1))
        self.assertEqual(trace.reads.skills, {"demo-skill": 1})
        self.assertEqual(trace.reads.tools, {"continuity_plan:rules.usage": 1})

    def test_continuity_mcp_calls_are_counted_by_tool_and_plan_action(self):
        trace = self.read(
            mcp(0, "continuity_progress", {"note": "x"}),
            mcp(1, "continuity_progress", {"note": "y"}),
            mcp(2, "continuity_plan", {"action": "todo.list"}),
            mcp(3, "continuity_plan", {"action": "rules.attachment", "sha256": DIGEST.upper()}),
            mcp(4, "continuity_help", {"topic": "rules.usage"}),
            mcp(5, "search_service.web_run", {"query": "x"}, server="codex_apps"),  # another server
            mcp(6, "inbox", {"action": "list"}),  # the server's older tool names
        )
        self.assertEqual(trace.reads.mcp_calls, 6)
        self.assertEqual(
            trace.reads.tools,
            {
                "continuity_progress": 2,
                "continuity_plan:todo.list": 1,
                "continuity_plan:rules.attachment": 1,
                "continuity_help:rules.usage": 1,
                "continuity_inbox": 1,
            },
        )
        self.assertEqual(trace.reads.attachments, [DIGEST])
        self.assertEqual(trace.calls, 7)  # usage counts every call, whatever its server

    def test_the_summary_names_paths_as_the_repository_does(self):
        trace = job_trace.Trace()
        for path, how in [
            ("/work/repo.wt/card/docs/a.md", READ),  # the card worktree
            ("/work/repo/docs/a.md", READ),  # the control root: the same document
            ("MASTER.md", READ),  # relative, taken as the repository names it
            ("/work/repo/src/deep/x.py", READ),
            ("/var/log/app.log", READ),  # an outside file is kept as written, last
            ("/var/tmp/dispatch/logs", READ),  # outside and no file: counted only
            ("/work/repo/../other/docs/b.md", READ),  # escapes the root, a document: kept
            ("~/.codex/skills/demo/SKILL.md", READ),  # a skill is known by its name
            ("/work/repo/.agents/skills/inner/SKILL.md", READ),  # a skill inside the repository
            ("C:\\work\\repo\\docs\\win.md", READ),  # a Windows job of the same checkout
        ]:
            trace.reads.read(path, how)
        trace.reads.mcp("continuity", "continuity_start")
        value = job_trace.reads_summary(
            trace, roots=["/work/repo", "/work/repo.wt/card", "C:\\work\\repo"], rules=["b", "a", "b", 7], rules_source="assembly"
        )
        self.assertEqual(job_trace.is_reads(value), True)
        self.assertEqual(
            list(value["paths"]),
            [
                "docs/a.md", ".agents/skills/inner/SKILL.md", "/work/other/docs/b.md", "MASTER.md",
                "docs/win.md", "/var/log/app.log", "src/deep/x.py",
            ],
        )
        self.assertEqual(value["paths"]["docs/a.md"], 2)
        self.assertEqual((value["distinct"], value["outside"], value["paths_omitted"]), (7, 4, 0))
        self.assertEqual(
            (value["skills"], value["rules"], value["rules_source"]),
            (["demo", "inner"], ["b", "a"], "assembly"),
        )
        self.assertEqual((value["mcp"], value["mcp_calls"]), ({"continuity_start": 1}, 1))

    def test_the_summary_keeps_documents_first_within_its_bound(self):
        trace = job_trace.Trace()
        for index in range(150):
            trace.reads.read(f"/work/repo/src/file{index}.py")
        trace.reads.read("/work/repo/docs/late.md")
        value = job_trace.reads_summary(trace, roots=["/work/repo"])
        self.assertEqual(len(value["paths"]), job_trace.MAX_READ_PATHS)
        self.assertEqual(value["paths_omitted"], 151 - job_trace.MAX_READ_PATHS)
        self.assertIn("docs/late.md", value["paths"])
        self.assertEqual((value["distinct"], value["reads"]), (151, 151))

    def test_tracking_stays_bounded_while_the_counts_keep_going(self):
        reads = job_trace.Reads()
        for index in range(job_trace.MAX_READ_TRACKED + 50):
            reads.read(f"/work/repo/src/file{index}.py")
        reads.read("/work/repo/src/file0.py")
        self.assertEqual(len(reads.paths), job_trace.MAX_READ_TRACKED)
        self.assertEqual((reads.reads, reads.paths["/work/repo/src/file0.py"]), (job_trace.MAX_READ_TRACKED + 51, 2))
        for index in range(70):
            reads.mcp("continuity", f"continuity_tool{index}")
        self.assertEqual((len(reads.tools), reads.mcp_calls), (job_trace.MAX_READ_TOOLS, 70))
        for index in range(40):
            reads.read(f"/srv/skills/skill{index}/SKILL.md", "editor")
        self.assertEqual(len(reads.skills), job_trace.MAX_SKILLS)
        for index in range(20):
            reads.attachment(f"{index:064x}")
        self.assertEqual(len(reads.attachments), job_trace.MAX_ATTACHMENTS)
        reads.attachment("not-a-digest")
        self.assertEqual(len(reads.attachments), job_trace.MAX_ATTACHMENTS)

    def test_the_rules_a_prompt_delivers(self):
        prompt = (
            "Project rules:\n[worker] alpha: First worker rule\n[lane:main] lane-only: text that goes on\n\n"
            "How to work\n----- Task -----\n\nLane rules:\n[lane:main] beta: lane rule\n\n"
            "Domain rules:\n[all] gamma: domain rule\n\nAssigned work {}\n[worker] not-a-rule: body text\n"
        )
        self.assertEqual(job_trace.delivered_rules(prompt), ["alpha", "lane-only", "beta", "gamma"])
        self.assertEqual(job_trace.delivered_rules("Project rules:\n\nHow to work"), [])
        self.assertIsNone(job_trace.delivered_rules("Continue the assigned task; preserve completed progress."))
        self.assertIsNone(job_trace.delivered_rules(""))



class AggregateTests(unittest.TestCase):
    """Rules, documents, skills and tools aggregated over synthetic jobs of a Git checkout."""

    T1 = "2026-01-01T00:00:00+00:00"
    T2 = "2026-02-01T00:00:00+00:00"
    T3 = "2026-03-01T00:00:00+00:00"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.repo = self.tmp / "repo"
        self.data = self.tmp / "data"
        for name in ("AGENTS.md", "MASTER.md", "STATUS.md", "src/x.py", "docs/a.md", "docs/reference/b.md", "docs/gone.md"):
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name + "\n", encoding="utf-8")
        for skill in ("demo", "other"):
            path = self.repo / ".codex" / "skills" / skill / "SKILL.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("---\nname: " + skill + "\n---\n", encoding="utf-8")
        (self.repo / "docs" / "img").mkdir()
        (self.repo / "docs" / "img" / "logo.png").write_bytes(b"\x89PNG")
        (self.repo / ".venv" / "cache").mkdir(parents=True)
        (self.repo / ".venv" / "cache" / "README.md").write_text("not a document\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q", "-b", "main"], check=True)
        git(self.repo, "add", "-A")
        self.commit("init", self.T1)
        (self.repo / "docs" / "late.md").write_text("late\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        self.commit("late", self.T2)
        git(self.repo, "rm", "-q", "docs/gone.md")
        self.commit("gone", self.T3)

    def commit(self, message, date):
        subprocess.run(
            ["git", "-C", str(self.repo), "-c", "user.email=t@example.test", "-c", "user.name=t", "commit", "-qm", message],
            check=True,
            env={**os.environ, "GIT_COMMITTER_DATE": date},
        )

    def reads(self, paths=(), skills=(), rules=(), source="assembly", tools=None, attachments=(), roots=None):
        """A stored reads summary for what a job read under the checkout."""
        trace = job_trace.Trace()
        for path in paths:
            trace.reads.read(str(self.repo / path) if not path.startswith(("~", "/")) else path)
        for skill in skills:
            trace.reads.read(f"/srv/skills/{skill}/SKILL.md")
        for tool, count in (tools or {}).items():
            for _ in range(count):
                trace.reads.mcp("continuity", tool, {"action": "x"} if tool == "continuity_plan" else {})
        for digest in attachments:
            trace.reads.attachment(digest)
        return job_trace.reads_summary(
            trace, roots=roots if roots is not None else [str(self.repo)], rules=list(rules), rules_source=source
        )

    def job(self, job_id, dispatched, **what):
        return {
            "job_id": job_id,
            "task_id": "task-" + job_id[-1],
            "dispatched_at": dispatched,
            "reads": self.reads(**what),
        }

    def rules(self):
        attachment = self.tmp / "attachment.txt"
        attachment.write_text("policy attachment\n", encoding="utf-8")
        specs = {
            "cite-docs": "Read docs/reference/b.md and AGENTS.md before changing sources.",
            "dir-scope": "Keep research notes under docs/.",
            "skill-rule": "Use the demo skill for releases.",
            "attachment-rule": "Follow the attached logging policy.",
            "script-rule": "Run scripts/gates/run-all.sh before a merge.",
            "prose": "Balance latency/quality and UI/UX; see IETF/ITU-T for naming.",
            "never-read": "Follow docs/never.md in every change.",
        }
        for rule_id, text in specs.items():
            put_rule(
                self.data,
                project_id="sample",
                rule_id=rule_id,
                text=text,
                audience="worker",
                attachment_file=attachment if rule_id == "attachment-rule" else None,
            )
        return _all_rules(self.data, "sample")

    def test_rules_are_counted_by_delivery_and_by_what_they_name(self):
        rules = self.rules()
        digest = next(row["attachment"]["sha256"] for row in rules if row["rule_id"] == "attachment-rule")
        ids = [row["rule_id"] for row in rules]
        records = [
            self.job("job-1", self.T2, paths=["docs/reference/b.md"], rules=ids),
            self.job("job-2", self.T2, paths=["AGENTS.md", "docs/a.md"], skills=["demo"], attachments=[digest.upper()], rules=ids),
            self.job("job-3", self.T2, paths=["src/x.py"], rules=ids),
        ]
        report = rule_usage.aggregate(records, rules, self.repo, roots=[str(self.repo)], min_jobs=3)
        rows = {row["rule_id"]: row for row in report["rules"]}
        self.assertEqual(
            {rule_id: (row["delivered"], row["opened"]) for rule_id, row in rows.items()},
            {
                "cite-docs": (3, 2),
                "dir-scope": (3, 2),  # a read anywhere under docs/
                "skill-rule": (3, 1),  # the skill the rule names was loaded
                "attachment-rule": (3, 1),  # the attachment was read by its digest
                "script-rule": (3, 0),  # a script to run, never opened
                "prose": (3, 0),  # names nothing that is a file
                "never-read": (3, 0),
            },
        )
        self.assertEqual(rows["cite-docs"]["names"], ["docs/reference/b.md", "AGENTS.md"])
        self.assertEqual(rows["dir-scope"]["names"], ["docs"])
        self.assertEqual(rows["prose"]["names"], [])
        self.assertTrue(rows["attachment-rule"]["attachment"])
        self.assertEqual((rows["cite-docs"]["status"], rows["cite-docs"]["scope"]), ("active", "project"))
        self.assertEqual(report["never_opened"]["rules"], ["never-read", "script-rule"])
        # A rule that names nothing cannot be judged, however often it was delivered.
        self.assertFalse(rows["prose"]["never_opened"])
        self.assertEqual((report["jobs"], report["jobs_with_rules"], report["rules_inherited"]), (3, 3, 0))

    def test_a_rule_nobody_delivered_is_listed_while_active_and_dropped_once_retired(self):
        rules = self.rules()
        put_rule(self.data, project_id="sample", rule_id="prose", text="Balance latency/quality.", audience="worker", update=True)
        from continuity_plane.rules_delivery import retire_rule

        retire_rule(self.data, project_id="sample", rule_id="prose", reason="merged into another rule")
        rules = _all_rules(self.data, "sample")
        records = [self.job("job-1", self.T2, rules=["cite-docs"])]
        report = rule_usage.aggregate(records, rules, self.repo)
        rows = {row["rule_id"]: row for row in report["rules"]}
        self.assertEqual((rows["cite-docs"]["delivered"], rows["cite-docs"]["status"]), (1, "active"))
        # active rules that reached nobody in the window are still listed
        self.assertEqual((rows["skill-rule"]["delivered"], rows["skill-rule"]["opened"]), (0, 0))
        self.assertNotIn("prose", rows)  # retired and undelivered
        unknown = rule_usage.aggregate(
            [self.job("job-9", self.T2, rules=["gone-rule"])], rules, self.repo
        )["rules"][0]
        self.assertEqual((unknown["rule_id"], unknown["status"], unknown["names"]), ("gone-rule", "unknown", []))

    def test_documents_are_counted_against_the_jobs_that_could_open_them(self):
        records = [
            self.job("job-1", "2026-01-15T00:00:00+00:00", paths=["docs/a.md", "docs/gone.md"]),
            self.job("job-2", "2026-02-15T00:00:00+00:00", paths=["AGENTS.md"]),
        ]
        report = rule_usage.aggregate(records, [], self.repo, min_jobs=1)
        rows = {row["path"]: row for row in report["documents"]}
        self.assertEqual((rows["docs/late.md"]["opened"], rows["docs/late.md"]["available"]), (0, 1))
        self.assertEqual((rows["docs/gone.md"]["opened"], rows["docs/gone.md"]["available"]), (1, 2))
        self.assertFalse(rows["docs/gone.md"]["in_checkout"])
        self.assertEqual((rows["AGENTS.md"]["opened"], rows["AGENTS.md"]["available"]), (1, 2))
        self.assertEqual((rows["MASTER.md"]["opened"], rows["MASTER.md"]["available"]), (0, 2))
        self.assertEqual(
            sorted(report["never_opened"]["documents"]),
            sorted(["docs/late.md", "MASTER.md", "STATUS.md", "docs/reference/b.md"]),
        )
        self.assertNotIn("docs/img/logo.png", rows)  # not a text document
        self.assertNotIn(".venv/cache/README.md", rows)  # a cache directory is not walked
        self.assertEqual((report["jobs_reading_documents"], report["file_reads"]), (2, 3))

    def test_skills_and_tools_are_counted_per_job(self):
        records = [
            self.job("job-1", self.T2, skills=["demo", "continuity-plane"], tools={"continuity_progress": 3, "continuity_plan:todo.list": 1}),
            self.job("job-2", self.T2, skills=["continuity-plane"], tools={"continuity_progress": 1}),
            self.job("job-3", self.T2),
        ]
        report = rule_usage.aggregate(records, [], self.repo, min_jobs=2)
        skills = {row["name"]: row for row in report["skills"]}
        self.assertEqual((skills["demo"]["loaded"], skills["demo"]["available"], skills["demo"]["in_checkout"]), (1, 3, True))
        self.assertEqual(
            (skills["continuity-plane"]["loaded"], skills["continuity-plane"]["in_checkout"]), (2, False)
        )
        self.assertEqual((skills["other"]["loaded"], skills["other"]["never_opened"]), (0, True))
        self.assertEqual(report["never_opened"]["skills"], ["other"])
        self.assertEqual(
            report["tools"],
            [
                {"tool": "continuity_progress", "calls": 4, "jobs": 2},
                {"tool": "continuity_plan:todo.list", "calls": 1, "jobs": 1},
            ],
        )
        self.assertEqual((report["mcp_calls"], report["jobs_loading_skills"]), (5, 2))
        self.assertEqual((report["jobs"], report["jobs_with_reads"], report["jobs_without_reads"]), (3, 3, 0))



    def test_a_resumed_job_takes_the_rules_of_the_job_it_continues(self):
        rules = self.rules()
        ids = [row["rule_id"] for row in rules]
        first = self.job("job-1", self.T2, paths=["docs/reference/b.md"], rules=ids)
        resumed = {"job_id": "job-2", "task_id": "task-1", "dispatched_at": self.T3, "reads": self.reads(source=None)}
        elsewhere = {"job_id": "job-3", "task_id": "task-9", "dispatched_at": self.T3, "reads": self.reads(source=None)}
        report = rule_usage.aggregate([first, resumed, elsewhere], rules, self.repo)
        self.assertEqual((report["jobs_with_rules"], report["rules_inherited"]), (2, 1))
        self.assertEqual(resumed["reads"]["rules_source"], "inherited")
        self.assertIsNone(elsewhere["reads"]["rules_source"])
        self.assertEqual({row["rule_id"]: row["delivered"] for row in report["rules"]}["cite-docs"], 2)

    def test_rule_references_are_files_by_extension_or_by_the_checkout(self):
        text = (
            "Read docs/reference/b.md, keep notes under docs/ and run scripts/gates/run-all.sh; "
            "see IETF/ITU-T/3GPP, UI/UX and min/max_providers. Never touch /var/tmp or /etc."
        )
        self.assertEqual(
            rule_usage.rule_references(text, self.repo, [str(self.repo)]),
            ["docs/reference/b.md", "docs", "scripts/gates/run-all.sh"],
        )
        # The checkout's own absolute path is named as the repository names it.
        self.assertEqual(
            rule_usage.rule_references(f"Read {self.repo}/docs/a.md before the change.", self.repo, [str(self.repo)]),
            ["docs/a.md"],
        )
        self.assertEqual(rule_usage.skills_named("Use the demo-skill for releases.", {"demo-skill", "other"}), ["demo-skill"])
        self.assertEqual(rule_usage.skills_named("A demonstration of naming.", {"demo"}), [])

    def test_rows_are_bounded_and_the_report_stays_within_one_output(self):
        rules = [
            {"rule_id": f"rule-{index:03d}", "text": f"Read docs/r{index}.md first.", "status": "active", "scope": "project"}
            for index in range(150)
        ]
        ids = [row["rule_id"] for row in rules]
        records = [
            self.job(
                f"job-{index}",
                self.T2,
                paths=[f"docs/file{number}.md" for number in range(index * 6, index * 6 + 6)],
                rules=ids,
            )
            for index in range(25)
        ]
        report = rule_usage.aggregate(records, rules, self.repo, min_jobs=20)
        self.assertEqual((len(report["rules"]), report["rules_total"]), (rule_usage.ROW_LIMIT, 150))
        self.assertEqual(report["rules"][0]["rule_id"], "rule-000")  # the most delivered first
        self.assertEqual(len(report["never_opened"]["rules"]), rule_usage.ROW_LIMIT)
        # the 150 documents read, plus the six the checkout itself holds
        self.assertEqual(
            (len(report["documents"]), report["documents_total"]),
            (rule_usage.ROW_LIMIT, 150 + len(rule_usage.checkout_documents(self.repo)[0])),
        )
        self.assertLessEqual(len(json.dumps(report)), 65536)

    def test_the_text_report_names_each_section(self):
        rules = self.rules()
        records = [
            self.job("job-1", self.T2, paths=["AGENTS.md"], skills=["demo"], rules=["cite-docs"], tools={"continuity_progress": 2}),
            {"job_id": "job-2", "task_id": "task-2", "dispatched_at": self.T2, "reads": None},
        ]
        report = rule_usage.aggregate(records, rules, self.repo, min_jobs=1, since="30d", rescanned=1, project_id="sample")
        lines = rule_usage.table(report).splitlines()
        self.assertEqual(
            lines[0],
            "rule usage project=sample since=30d: jobs=2 with_reads=1 without_reads=1 rescanned=1 | "
            "file_reads=2 searches=0 jobs_reading_documents=1 jobs_with_rules=1 mcp_calls=2",
        )
        self.assertIn("  cite-docs                                          1       1  docs/reference/b.md, AGENTS.md", lines)
        self.assertTrue(any(line.startswith("  7 rule(s); delivered to at least 1 jobs and never opened: ") for line in lines))
        self.assertTrue(
            [line for line in lines if line.strip().startswith("MASTER.md")][0].endswith(
                "  0       1  NEVER OPENED"
            )
        )
        self.assertTrue(any("available to at least 1 jobs and never opened: " in line and "MASTER.md" in line for line in lines))
        skills = {line.split()[0]: line for line in lines if line.startswith("  ") and "NEVER" not in line and line.strip() and line.split()[0] in ("demo", "other", "continuity_progress")}
        self.assertTrue(skills["demo"].endswith("  1       1"))
        self.assertTrue(
            [line for line in lines if line.strip().startswith("other")][0].endswith("  0       1  NEVER OPENED")
        )
        self.assertTrue(skills["continuity_progress"].endswith("  2       1"))
        self.assertTrue(lines[-1].startswith("jobs without reads ended without an output the trace reads"))
        self.assertLessEqual(max(len(line) for line in lines), 200)
        from continuity_plane.planning_api import render

        self.assertEqual(render(report, format="brief", max_output_bytes=8192).splitlines()[0], lines[0])



def stored_reads():
    """A reads summary as a finished job stores it."""
    return {
        "schema_version": job_trace.READS_SCHEMA,
        "commands": 1,
        "reads": 1,
        "searches": 0,
        "editor_reads": 0,
        "distinct": 1,
        "paths": {"MASTER.md": 1},
        "paths_omitted": 0,
        "outside": 0,
        "mcp_calls": 0,
        "mcp": {},
        "skills": [],
        "rules": ["cite-docs"],
        "rules_source": "prompt",
        "attachments": [],
    }


class ReportTests(unittest.TestCase):
    """continuity rules usage over a data root of finished jobs, with and without a rescan."""

    PROMPT = (
        "Project rules:\n[worker] cite-docs: Read docs/a.md before changing sources.\n\n"
        "How to work\n----- Task -----\n\nAssigned work {}\n"
    )
    CONTINUATION = "Continue the assigned task; preserve completed progress.\n"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.repo = self.tmp / "repo"
        self.data = self.tmp / "data"
        (self.repo / "docs").mkdir(parents=True)
        for name in ("AGENTS.md", "MASTER.md", "docs/a.md"):
            (self.repo / name).write_text(name + "\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "init", "-q", "-b", "main"], check=True)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        register_project(self.data, project_id="sample", control_root=self.repo)
        put_rule(
            self.data,
            project_id="sample",
            rule_id="cite-docs",
            text="Read docs/a.md before changing sources.",
            audience="worker",
        )
        self.now = datetime.now(UTC)
        self.history = {}
        self.index = {}
        output = stream(
            {"type": "thread.started", "thread_id": "thread-1"},
            command(0, "sed -n 1,5p " + str(self.repo / "docs" / "a.md"), 0, "a"),
            command(1, 'git commit -m "docs/a.md is not a read"', 0, ""),
            mcp(2, "continuity_plan", {"action": "rules.usage"}),
            {"type": "turn.completed", "usage": CODEX_USAGE},
        )
        self.job("job-plain", "card-1", "completed", output, self.PROMPT, finished=self.now - timedelta(days=3))
        self.job("job-resumed", "card-1", "completed", output, self.CONTINUATION, finished=self.now - timedelta(days=2))
        self.job("job-old", "card-2", "completed", output, self.PROMPT, finished=self.now - timedelta(days=400))
        self.job("job-silent", "card-3", "completed", None, self.PROMPT)
        self.job("job-running", "card-4", "running", output, self.PROMPT)
        self.job("job-stored", "card-5", "completed", output, self.PROMPT, reads=stored_reads(), usage=stored_usage())
        self.flush()

    def flush(self):
        (self.data / "projects/sample/worker-job-history.json").write_text(json.dumps(self.history), encoding="utf-8")
        (self.data / "projects/sample/worker-jobs.json").write_text(json.dumps(self.index), encoding="utf-8")

    def job(self, job_id, card, status, output, prompt, *, finished=None, reads=None, usage=None):
        finished = (finished or self.now).isoformat()
        directory = self.data / "projects/sample/worker-jobs" / job_id
        directory.mkdir(parents=True)
        document = {
            "job_id": job_id,
            "task_id": card,
            "model": "model-a",
            "assignee": "worker-1",
            "status": status,
            "job_status": status,
            "dispatched_at": finished,
            "started_at": finished,
            "worktree": str(self.repo) + ".wt/card",
            **({"finished_at": finished} if status in job_trace.ENDED else {}),
            **({"reads": reads} if reads else {}),
            **({"usage": usage} if usage else {}),
        }
        (directory / "job.json").write_text(json.dumps(document), encoding="utf-8")
        (directory / "result.json").write_text(
            json.dumps({"status": status, "attempt_id": job_id, "finished_at": finished}), encoding="utf-8"
        )
        (directory / "prompt.txt").write_text(prompt, encoding="utf-8")
        if output is not None:
            (directory / "output.jsonl").write_text(output, encoding="utf-8")
        self.history[job_id] = {key: value for key, value in document.items()}
        self.index[card] = {**document, "task_id": card}

    def read(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def test_rescan_reads_jobs_stored_without_reads_and_keeps_them(self):
        report = rule_usage.report(self.data, project_id="sample", since="all", rescan=True)
        self.assertEqual(
            (report["jobs"], report["jobs_with_reads"], report["jobs_without_reads"], report["rescanned"]),
            (5, 4, 1, 3),
        )
        base = self.data / "projects/sample"
        reads = self.read(base / "worker-jobs/job-plain/job.json")["reads"]
        # A card's worktree read is named as the control root's repository names it.
        self.assertEqual(reads["paths"], {"docs/a.md": 1})
        self.assertEqual((reads["rules"], reads["rules_source"]), (["cite-docs"], "prompt"))
        self.assertEqual(self.read(base / "worker-job-history.json")["job-plain"]["reads"], reads)
        self.assertEqual(self.read(base / "worker-jobs.json")["card-1"]["reads"]["paths"], {"docs/a.md": 1})
        # A job that already stores its reads is left alone; one without output stores none.
        self.assertEqual(self.read(base / "worker-jobs/job-stored/job.json")["reads"], stored_reads())
        self.assertNotIn("reads", self.read(base / "worker-jobs/job-silent/job.json"))
        rows = {row["rule_id"]: row for row in report["rules"]}
        # The resumed job's continuation lists no rules: it holds those of the job it continues.
        self.assertEqual((rows["cite-docs"]["delivered"], rows["cite-docs"]["opened"]), (4, 3))
        self.assertEqual((report["jobs_with_rules"], report["rules_inherited"]), (4, 1))
        resumed = self.read(base / "worker-jobs/job-resumed/job.json")["reads"]
        self.assertEqual((resumed["rules"], resumed["rules_source"]), ([], None))
        again = rule_usage.report(self.data, project_id="sample", since="all")
        self.assertEqual((again["jobs_with_reads"], again["rescanned"], again["rules_inherited"]), (4, 0, 1))

    def test_the_rescan_is_bounded_by_the_window(self):
        report = rule_usage.report(self.data, project_id="sample", since="7d", rescan=True)
        self.assertEqual((report["jobs"], report["rescanned"]), (4, 2))
        self.assertNotIn("reads", self.read(self.data / "projects/sample/worker-jobs/job-old/job.json"))
        self.assertEqual(rule_usage.report(self.data, project_id="sample", since="all", rescan=True)["rescanned"], 1)

    def test_a_usage_rescan_fills_the_reads_in_the_same_pass(self):
        self.assertEqual(usage_report(self.data, project_id="sample", since="all", rescan=True)["rescanned"], 3)
        stored = self.read(self.data / "projects/sample/worker-jobs/job-plain/job.json")
        self.assertEqual((stored["usage"]["input_tokens"], stored["reads"]["rules"]), (1000, ["cite-docs"]))
        report = rule_usage.report(self.data, project_id="sample", since="all")
        self.assertEqual((report["jobs_with_reads"], report["rescanned"]), (4, 0))

    def test_the_command_the_plan_action_and_what_the_plan_action_refuses(self):
        report = rule_usage.report(self.data, project_id="sample", since="all", rescan=True)
        base = ["rules", "usage", "--project-id", "sample", "--data-root", str(self.data), "--since", "all"]
        code, out, err = run(*base)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith("rule usage project=sample since=all: jobs=5 with_reads=4 without_reads=1 | "))
        self.assertIn("cite-docs", out)
        self.assertIn("continuity_plan:rules.usage", out)
        code, out, err = run(*base, "--format", "json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["rules"], report["rules"])
        self.assertLessEqual(len(out), 65536)
        code, out, err = run("rules", "usage", "--project-id", "other", "--data-root", str(self.data), "--since", "all")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("project other is not registered", err)
        with self.assertRaises(ValueError):
            rule_usage.report(self.data, project_id="sample", since="soon")
        with self.assertRaises(ValueError):
            rule_usage.report(self.data, project_id="sample", since="all", min_jobs=0)
        with self.assertRaises(ValueError):
            rule_usage.report(self.data, project_id="missing", since="all")
        # The plan action reads the same report; a rescan and text stay CLI-only.
        self.assertIn("rules.usage", OPERATIONS)
        self.assertIn("rules.usage", READ_ACTIONS)
        value = execute(
            "rules.usage", {"since": "all", "min_jobs": 2}, root=str(self.repo), project_id="sample", data_root=str(self.data)
        )
        self.assertEqual((value["schema_version"], value["min_jobs"], value["jobs"]), (rule_usage.USAGE_SCHEMA, 2, 5))
        self.assertIn("rule usage project=sample", render(value, format="brief", max_output_bytes=8192))
        with self.assertRaises(ValueError):
            execute("rules.usage", {"since": "all", "rescan": True}, root=str(self.repo), project_id="sample", data_root=str(self.data))
        with self.assertRaises(ValueError):
            execute("rules.usage", {"since": "all", "format": "text"}, root=str(self.repo), project_id="sample", data_root=str(self.data))



class JobEndTests(EmptyRoundGuardBase):
    """A dispatched job keeps its reads next to its usage and names the rules its packet delivered."""

    ROWS = [
        {"type": "thread.started", "thread_id": "owned-thread"},
        command(0, "sed -n 1,40p MASTER.md", 0, "rules"),
        command(1, 'git commit -m "MASTER.md is not a read"', 0, ""),
        mcp(2, "continuity_progress", {"note": "step"}),
        {"type": "item.completed", "item": {"id": "item_3", "type": "agent_message", "text": "# Report\n\nChanged nothing."}},
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 1200, "cached_input_tokens": 1000, "cache_write_input_tokens": 0, "output_tokens": 80, "reasoning_output_tokens": 30},
        },
    ]

    def setUp(self):
        super().setUp()
        (self.root / "MASTER.md").write_text("rules\n", encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "docs")
        put_rule(
            self.data, project_id="sample", rule_id="read-master", text="Read MASTER.md before changing anything.", audience="worker"
        )
        argv = [sys.executable, "-c", printer(self.ROWS), "{prompt}"]
        configure(self.data, model="tracer", provider="custom", argv=argv, resume_argv=[*argv, "{thread_id}"])

    def read(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def strip(self, path, keys, *nest):
        """Drop fields from a stored JSON document, inside a nested row when named."""
        document = self.read(path)
        target = document
        for key in nest:
            target = target[key]
        for key in keys:
            target.pop(key, None)
        Path(path).write_text(json.dumps(document), encoding="utf-8")

    def usage(self, *more, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            stopped = None
            try:
                returned = entrypoint(["rules", "usage", "--project-id", "sample", "--data-root", str(self.data), "--since", "all", *more])
            except SystemExit as exc:
                stopped, returned = exc, exc.code
        self.assertEqual(returned, code, err.getvalue() or stopped)
        return out.getvalue().strip()

    def test_the_job_keeps_its_reads_next_to_its_usage(self):
        result = self.dispatch(model="tracer", reassign=True, reassign_actor="worker", assignee="tracer")
        self.assertEqual(result["status"], "completed", result)
        reads = result["reads"]
        self.assertEqual(reads["paths"], {"MASTER.md": 1})
        self.assertEqual((reads["rules"], reads["rules_source"]), (["read-master"], "assembly"))
        self.assertEqual((reads["mcp"], reads["searches"], reads["outside"]), ({"continuity_progress": 1}, 0, 0))
        base = project_data_dir(self.data, "sample")
        job_dir = base / "worker-jobs" / result["job_id"]
        for stored in (
            self.read(job_dir / "result.json"),
            self.read(job_dir / "job.json"),
            self.read(base / "worker-job-history.json")[result["job_id"]],
            self.read(base / "worker-jobs.json")["task"],
        ):
            self.assertEqual(stored["reads"], reads)
            self.assertEqual(stored["usage"]["input_tokens"], 1200)
        # The dispatch recorded what the packet delivered, so the prompt is not read back.
        self.assertEqual(self.read(job_dir / "job.json")["rules_delivered"], ["read-master"])
        self.assertIn("[worker] read-master: Read MASTER.md", (job_dir / "prompt.txt").read_text(encoding="utf-8"))

    def test_rules_usage_reports_the_job_and_the_plan_action_reads_it(self):
        self.dispatch(model="tracer", reassign=True, reassign_actor="worker", assignee="tracer")
        self.assertTrue(
            self.usage().startswith("rule usage project=sample since=all: jobs=1 with_reads=1 without_reads=0 | ")
        )
        report = json.loads(self.usage("--format", "json"))
        self.assertEqual((report["schema_version"], report["jobs_with_reads"], report["rules_inherited"]), (rule_usage.USAGE_SCHEMA, 1, 0))
        rows = {row["rule_id"]: row for row in report["rules"]}
        self.assertEqual(
            (rows["read-master"]["delivered"], rows["read-master"]["opened"], rows["read-master"]["names"]),
            (1, 1, ["MASTER.md"]),
        )
        self.assertEqual({row["path"]: row["opened"] for row in report["documents"]}["MASTER.md"], 1)
        self.assertEqual(report["tools"], [{"tool": "continuity_progress", "calls": 1, "jobs": 1}])
        value = execute("rules.usage", {"since": "all"}, root=str(self.root), project_id="sample", data_root=str(self.data))
        self.assertEqual((value["jobs"], value["rules"][0]["rule_id"]), (1, "read-master"))
        with self.assertRaises(ValueError):
            execute("rules.usage", {"since": "all", "rescan": True}, root=str(self.root), project_id="sample", data_root=str(self.data))
        with self.assertRaises(ValueError):
            execute("rules.usage", {"since": "all", "format": "text"}, root=str(self.root), project_id="sample", data_root=str(self.data))

    def test_a_resumed_job_keeps_the_rules_of_its_session(self):
        self.round(model="tracer", reassign=True, reassign_actor="worker", assignee="tracer")
        self.commit("work")
        second = self.round(model="tracer", resume=True)
        first, resumed = self.attempts()
        self.assertEqual((first["rules_delivered"], resumed["rules_delivered"]), (["read-master"], ["read-master"]))
        # Rules come from the assembly, whether or not the continuation text repeats them.
        self.assertEqual((second["reads"]["rules"], second["reads"]["rules_source"]), (["read-master"], "assembly"))
        self.assertEqual(self.read(Path(resumed["job_dir"]) / "job.json")["rules_delivered"], ["read-master"])
        report = rule_usage.report(self.data, project_id="sample", since="all")
        self.assertEqual({row["rule_id"]: row["delivered"] for row in report["rules"]}["read-master"], 2)

    def test_an_older_job_is_read_back_from_its_prompt_markers(self):
        result = self.dispatch(model="tracer", reassign=True, reassign_actor="worker", assignee="tracer")
        base = project_data_dir(self.data, "sample")
        job_dir = base / "worker-jobs" / result["job_id"]
        # Before rules and reads were recorded, a job stored neither.
        self.strip(job_dir / "job.json", ("rules_delivered", "reads"))
        self.strip(job_dir / "result.json", ("reads",))
        self.strip(base / "worker-job-history.json", ("reads",), result["job_id"])
        self.strip(base / "worker-jobs.json", ("reads",), "task")
        self.assertEqual(json.loads(self.usage("--format", "json"))["jobs_with_reads"], 0)
        report = json.loads(self.usage("--rescan", "--format", "json"))
        self.assertEqual((report["rescanned"], report["jobs_with_reads"]), (1, 1))
        reads = self.read(job_dir / "job.json")["reads"]
        self.assertEqual((reads["paths"], reads["rules"], reads["rules_source"]), ({"MASTER.md": 1}, ["read-master"], "prompt"))
        self.assertEqual(self.read(base / "worker-jobs.json")["task"]["reads"], reads)
        self.assertEqual(json.loads(self.usage("--rescan", "--format", "json"))["rescanned"], 0)


if __name__ == "__main__":
    unittest.main()

