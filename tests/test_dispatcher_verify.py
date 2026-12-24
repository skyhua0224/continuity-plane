"""The dispatcher runs the verify commands itself: dispatcher-observed records, the stamp, VI-5.

A recorder adapter plays the worker: it commits in the card's linked worktree
and exits. After the job, the dispatcher runs the integration policy's
`verify` commands (or the job's `--verify` list) in that checkout at the tip
the fetch-back verified and stores a record with authority
`dispatcher-observed`. Three such records failing at three commits stop the
next dispatch in enforce mode and warn in observe mode.
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from continuity_plane import diagnostics, dispatcher_verify, verification_gate as vg
from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import (
    CollaborationRegistryError,
    _load_ledger,
    add_task,
    list_changes,
    register_project,
    update_task,
)
from continuity_plane.controller_lease import acquire
from continuity_plane.project_context import context_set
from continuity_plane.worker_dispatch import configure, dispatch

TOKEN = "verify-test-token-0123456789"
CONTROLLER = {"controller": "ctl", "controller_token": TOKEN}


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def passing(name="unit"):
    return {"name": name, "command": "python -m unittest", "result": "ok",
            "status": "pass", "required": True}


class DispatcherVerifyBase(unittest.TestCase):
    """A registered Git project with a policy on main, a linked worktree and a recorder adapter.

    The adapter prints a thread id (so the card can be resumed) and commits one
    file per attempt into the card worktree, so every attempt ends at a new tip.
    """

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / "repo"
        self.root.mkdir()
        self.data = self.tmp / "data"
        patcher = mock.patch.dict(
            os.environ, {"CONTINUITY_DATA_ROOT": str(self.data), "TMPDIR": str(self.tmp)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        for key in (
            "CONTINUITY_TASK_ID",
            "CONTINUITY_ROLE",
            "CONTINUITY_PROJECT_ID",
            "CONTINUITY_ASSIGNEE",
            "CONTINUITY_CONTROLLER",
            "CONTINUITY_CONTROLLER_TOKEN",
        ):
            os.environ.pop(key, None)
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.email", "t@example.test")
        git(self.root, "config", "user.name", "t")
        (self.root / "a.txt").write_text("one\n")
        git(self.root, "add", "a.txt")
        git(self.root, "commit", "-qm", "init")
        register_project(self.data, project_id="sample", control_root=self.root)
        self.worktree = self.tmp / "repo.wt/task"
        git(self.root, "worktree", "add", "-q", "-b", "task", str(self.worktree))
        self.runs = self.tmp / "runs.out"
        self.adapter("recorder")
        add_task(
            self.data,
            project_id="sample",
            task_id="task",
            lane_id="lane",
            mode="patch",
            priority="p1",
            title="Implement parser",
            objective="Focused fix",
            next_action="Run tests",
            exit_criteria=["PASS"],
            assignee="worker",
            branch="task",
            worktree=self.worktree,
            body="Implement the bounded parser",
        )

    def adapter(self, model, leave_dirty=False):
        code = (
            "import json, os, subprocess\n"
            f"runs = {str(self.runs)!r}\n"
            "n = (sum(1 for _ in open(runs)) if os.path.exists(runs) else 0) + 1\n"
            "open(runs, 'a').write('run\\n')\n"
            "open(f'work-{n}.txt', 'w').write(f'work {n}\\n')\n"
            "subprocess.run(['git', 'add', '-A'], check=True)\n"
            "subprocess.run(['git', 'commit', '-qm', f'work {n}'], check=True)\n"
            + ("open('wip.txt', 'w').write('unfinished\\n')\n" if leave_dirty else "")
            + "print(json.dumps({'type': 'thread.started', 'thread_id': 'owned-thread'}))\n"
            "print('done')\n"
        )
        argv = [sys.executable, "-c", code, "{prompt}"]
        configure(
            self.data,
            model=model,
            provider="custom",
            argv=argv,
            resume_argv=[*argv, "{thread_id}"],
        )

    def policy(self, *commands):
        """Write `[[verify]]` rows on main; each row is (name, command[, timeout])."""
        text = ""
        for row in commands:
            timeout = row[2] if len(row) > 2 else 600
            text += (
                f"\n[[verify]]\nname = {json.dumps(row[0])}\n"
                f"command = {json.dumps(row[1])}\ntimeout_seconds = {timeout}\n"
            )
        (self.root / vg.POLICY_FILE).write_text(text)
        git(self.root, "add", vg.POLICY_FILE)
        git(self.root, "commit", "-qm", "policy")

    def dispatch(self, **options):
        options.setdefault("model", "recorder")
        return dispatch(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="task",
            **options,
        )

    def round(self, **options):
        """One ended attempt: the first dispatch or a resume."""
        options.setdefault("resume", self.runs.exists())
        result = self.dispatch(**options)
        self.assertEqual(result["status"], "completed", result)
        return result

    def attempts(self):
        directory = self.data / "projects" / "sample" / "worker-jobs"
        return sorted(
            (json.loads(path.read_text()) for path in directory.glob("job-*/job.json")),
            key=lambda job: job["dispatched_at"],
        )

    def details(self):
        return _load_ledger(self.data, "sample")["task_details"].get("task") or {}

    def task(self):
        return _load_ledger(self.data, "sample")["tasks"][0]

    def observed(self):
        return [
            r
            for r in self.details().get("verification_records") or []
            if r.get("authority") == vg.DISPATCHER_AUTHORITY
        ]

    def events(self, name):
        return [
            row
            for row in list_changes(self.data, project_id="sample", max_results=500)[
                "changes"
            ]
            if row.get("event") == name
        ]

    def lease(self):
        acquire(self.data, "sample", owner="ctl", token=TOKEN, ttl_seconds=3600)

    def mode(self, value):
        context_set(self.data, "sample", str(self.root), verification_gate=value,
                    controller="ctl", controller_token=TOKEN)

    def refused(self, **options):
        with self.assertRaises(CollaborationRegistryError) as caught:
            self.dispatch(**options)
        return caught.exception

    def verified(self, status="completed", **job):
        """One after_job call at the worktree's HEAD for another card."""
        tip = git(self.worktree, "rev-parse", "HEAD")
        folder = self.tmp / "other-job"
        folder.mkdir(exist_ok=True)
        (folder / "job.json").write_text("{}")
        if len(_load_ledger(self.data, "sample")["tasks"]) == 1:
            add_task(
                self.data, project_id="sample", task_id="other", lane_id="lane",
                mode="review", priority="p1", title="Review", objective="Review",
                next_action="Review", exit_criteria=["PASS"],
            )
        out = dispatcher_verify.after_job(
            {"data_root": str(self.data), "project_id": "sample", "task_id": "other",
             "job_id": "job-other", "job_dir": str(folder), **job},
            {"observed_cwd": str(self.worktree), "status": status},
            {"status": "ok", "verified": [tip]},
        )
        return out, json.loads((folder / "job.json").read_text()).get("verification")

    def common(self, *argv, **flags):
        pairs = tuple(item for key, value in flags.items() for item in ("--" + key.replace("_", "-"), value))
        return ("--data-root", str(self.data), "--project-id", "sample", *argv, *pairs)

    def entry(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entrypoint(list(argv))
        return code, out.getvalue().strip(), err.getvalue().strip()


class ParseVerifyTests(unittest.TestCase):
    def test_rows_become_policy_shaped_commands(self):
        rows = dispatcher_verify.parse_verify(
            ["unit=python -m unittest -q", "lint=ruff check ."]
        )
        self.assertEqual([r["name"] for r in rows], ["unit", "lint"])
        self.assertEqual(rows[0]["command"], "python -m unittest -q")
        self.assertEqual(rows[0]["timeout_seconds"], vg.DEFAULT_TIMEOUT_SECONDS)
        self.assertTrue(rows[0]["required"])
        self.assertEqual(dispatcher_verify.parse_verify(None), [])

    def test_bad_rows_are_refused_before_any_worker_starts(self):
        for bad in (
            ["Bad Name=x"],
            ["no-separator"],
            ["x="],
            ["x=unbalanced 'quote"],
            ['x="unbalanced'],
            ["x=a", "x=b"],
            [f"c{i}=true" for i in range(vg.MAX_VERIFY + 1)],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                dispatcher_verify.parse_verify(bad)


class DispatcherRecordTests(DispatcherVerifyBase):
    def test_the_record_has_dispatcher_authority_and_the_tip_commit(self):
        self.policy(
            ("unit", "python -c print(1)"),
            ("lint", "python -c 'import sys; sys.exit(3)'"),
        )
        result = self.round()
        verify = result["dispatcher_verify"]
        tip = git(self.worktree, "rev-parse", "HEAD")
        self.assertEqual(verify["status"], "fail")
        self.assertEqual(verify["commit"], tip)
        self.assertEqual((verify["passed"], verify["failed"], verify["not_run"]), (1, 1, 0))
        self.assertEqual(verify["required_failed"], ["lint"])
        self.assertEqual(verify["source"], "policy")
        self.assertFalse(verify["dirty"])
        record = self.observed()[-1]
        self.assertEqual(record["commit"], tip)
        self.assertRegex(record["commit"], r"^[0-9a-f]{40}$")
        self.assertEqual(record["actor"], "dispatcher")
        self.assertEqual([c["status"] for c in record["checks"]], ["pass", "fail"])
        self.assertRegex(record["checks"][0]["result"], r"^0 in \d+\.\d\ds$")
        self.assertRegex(record["checks"][1]["result"], r"^3 in \d+\.\d\ds$")
        self.assertEqual(record["checks"][0]["output_tail"].strip(), "1")
        self.assertEqual(record["policy"]["origin"], "policy")
        self.assertEqual(record["policy"]["commit"], git(self.root, "rev-parse", "main"))
        self.assertEqual(record["unverified"], [])
        self.assertEqual(vg.stamp(self.task(), self.details())["summary"], "no commit")
        update_task(self.data, project_id="sample", task_id="task", commit=tip)
        self.assertEqual(vg.stamp(self.task(), self.details())["summary"],
                         "1/2 checks passed (dispatcher)")
        self.assertEqual(dispatcher_verify.report_state(self.data, "sample", "task")["commit"], tip)
        events = self.events("worker.verification-recorded")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["outcome"], "fail")
        self.assertEqual((events[0]["passed"], events[0]["failed"]), (1, 1))
        marker = json.loads((Path(self.attempts()[-1]["job_dir"]) / "job.json").read_text())
        self.assertEqual(marker["verification"]["status"], "fail")

    def test_a_passing_policy_passes(self):
        self.policy(("unit", "python -c print(1)"))
        result = self.round()
        self.assertEqual(result["dispatcher_verify"]["status"], "pass")
        self.assertEqual(result["dispatcher_verify"]["required_failed"], [])
        update_task(self.data, project_id="sample", task_id="task",
                    commit=git(self.worktree, "rev-parse", "HEAD"))
        self.assertEqual(vg.stamp(self.task(), self.details())["summary"],
                         "1/1 checks passed (dispatcher)")

    def test_a_commit_that_passed_before_is_not_run_again(self):
        ran = self.tmp / "ran.txt"
        command = f"{sys.executable} -c \"open({str(ran)!r}, 'a').write('x')\""
        self.policy(("unit", command))
        self.round()
        self.assertEqual(ran.read_text(), "x")
        out, shown = self.verified()
        self.assertEqual(ran.read_text(), "x")
        self.assertEqual((out["status"], out["reused_from"]["task_id"]), ("pass", "task"))
        self.assertEqual(shown["reused_from"], out["reused_from"])
        record = _load_ledger(self.data, "sample")["task_details"]["other"]["verification_records"][-1]
        self.assertEqual(record["authority"], vg.DISPATCHER_AUTHORITY)
        self.assertEqual(record["job_id"], self.observed()[0]["job_id"])
        self.assertEqual(record["recorded_at"], self.observed()[0]["recorded_at"])
        # A copy names the run it came from, not the copy before it.
        again, _ = self.verified()
        self.assertEqual(again["reused_from"], out["reused_from"])
        # Commands named at dispatch always run.
        self.verified(verify=[{"name": "unit", "command": command, "required": True}])
        self.assertEqual(ran.read_text(), "xx")
        # Uncommitted files are not the verified commit.
        (self.worktree / "wip.txt").write_text("x")
        self.verified()
        self.assertEqual(ran.read_text(), "xxx")

    def test_a_failed_run_or_other_commands_are_not_reused(self):
        ran = self.tmp / "ran.txt"
        write = f"{sys.executable} -c \"open({str(ran)!r}, 'a').write('x'); raise SystemExit(%d)\""
        self.policy(("unit", write % 1))
        self.round()
        self.verified()
        self.assertEqual(ran.read_text(), "xx")
        self.policy(("unit", write % 0))
        out, _ = self.verified()
        self.assertEqual(ran.read_text(), "xxx")
        self.assertNotIn("reused_from", out)
        self.assertIn("reused_from", self.verified()[0])
        self.policy(("unit", write % 0, 30))
        self.assertNotIn("reused_from", self.verified()[0])
        self.assertEqual(ran.read_text(), "xxxx")

    def test_only_a_known_unchanged_checkout_skips_in_any_mode(self):
        gate = self.tmp / "gate"
        self.policy(("unit", f"test ! -e {gate}"))
        start = dispatcher_verify.checkout_state(self.worktree)
        self.assertEqual(self.verified()[0]["status"], "pass")  # the pass a skip rests on
        for mode in ("patch", "scout", "review"):
            out, marker = self.verified(task_mode=mode, checkout_start=start)
            self.assertEqual((out["status"], marker["reason"]), ("skipped", "nothing changed"))
        for state in (None, {**start, "reflog": None}, {**start, "status": "?? file"}):
            out, _ = self.verified(task_mode="review", round_start=start, checkout_start=state)
            self.assertEqual(out["status"], "pass")
        git(self.worktree, "switch", "-qc", "side")
        git(self.worktree, "commit", "-qm", "side", "--allow-empty")
        git(self.worktree, "switch", "-q", "task")
        self.assertEqual(self.verified(checkout_start=start)[0]["status"], "pass")
        git(self.worktree, "config", "status.showUntrackedFiles", "no")
        start = dispatcher_verify.checkout_state(self.worktree)
        (self.worktree / "hidden").touch()
        self.assertTrue(self.verified(checkout_start=start)[0]["dirty"])

    def test_start_is_the_linked_worktrees_own_reflog(self):
        start = dispatcher_verify.checkout_state(self.worktree)
        self.policy(("unit", "true"))
        self.round()
        self.assertEqual(self.attempts()[0]["checkout_start"], start)

    def test_a_review_that_changed_code_answers_for_its_run(self):
        self.policy(("unit", f"{sys.executable} -c 'raise SystemExit(1)'"))
        self.round()
        tip = git(self.worktree, "rev-parse", "HEAD")
        out, _ = self.verified(task_mode="review", round_start={"head": "0" * 40})
        self.assertEqual(out["status"], "fail")
        update_task(self.data, project_id="sample", task_id="other", commit=tip)
        ledger = _load_ledger(self.data, "sample")
        card = next(t for t in ledger["tasks"] if t["task_id"] == "other")
        self.assertIn("verification failed", vg.completion_gaps(card, ledger["task_details"]["other"])[0])

    def test_without_commands_nothing_is_recorded(self):
        result = self.round()
        self.assertEqual(result["dispatcher_verify"], {"status": "none"})
        self.assertEqual(self.details().get("verification_records"), None)
        self.assertEqual(self.events("worker.verification-recorded"), [])
        self.assertEqual(vg.stamp(self.task(), self.details())["summary"], "no commit")
        self.assertEqual(
            dispatcher_verify.report_state(self.data, "sample", "task")["summary"],
            "no commit",
        )

    def test_a_head_the_fetch_did_not_verify_is_skipped(self):
        self.policy(("unit", "python -c print(1)"))
        self.round()
        job = self.attempts()[-1]
        before = len(self.details()["verification_records"])
        result = {"observed_cwd": str(self.worktree)}
        out = dispatcher_verify.after_job(job, result, {"status": "ok", "verified": ["0" * 40]})
        self.assertEqual(out["status"], "skipped")
        self.assertIn("not a commit the fetch-back verified", out["reason"])
        for fetch in (None, {"status": "failed", "verified": []}):
            out = dispatcher_verify.after_job(job, result, fetch)
            self.assertEqual(out["status"], "skipped")
        # The checkout moved past the tip the fetch verified.
        tip = git(self.worktree, "rev-parse", "HEAD")
        (self.worktree / "later.txt").write_text("later\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", "later")
        out = dispatcher_verify.after_job(job, result, {"status": "ok", "verified": [tip]})
        self.assertEqual(out["status"], "skipped")
        # No checkout at all: nothing runs, not even in the dispatcher's cwd.
        out = dispatcher_verify.after_job(
            {**job, "worktree": None}, {"observed_cwd": ""}, {"status": "ok", "verified": [tip]}
        )
        self.assertEqual((out["status"], out["reason"]), ("skipped", "the worker checkout is gone"))
        self.assertEqual(len(self.details()["verification_records"]), before)
        skipped = self.events("worker.verification-skipped")
        self.assertEqual(len(skipped), 5)
        self.assertIn("not a commit the fetch-back verified", skipped[0]["reason"])
        self.assertEqual(skipped[-1]["reason"], "the worker checkout is gone")
        marker = json.loads((Path(job["job_dir"]) / "job.json").read_text())
        self.assertEqual(marker["verification"]["status"], "skipped")

    def test_a_timeout_kills_the_process_group(self):
        late = self.tmp / "late.txt"
        script = self.tmp / "slow.py"
        script.write_text(
            "import sys, time\n"
            "time.sleep(3)\n"
            "open(sys.argv[1], 'w').write('x')\n"
        )
        self.policy(("slow", f"{sys.executable} {shlex.quote(str(script))} {shlex.quote(str(late))}", 1))
        started = time.monotonic()
        result = self.round()
        self.assertEqual(result["dispatcher_verify"]["status"], "fail")
        check = self.observed()[-1]["checks"][0]
        self.assertEqual(check["status"], "fail")
        elapsed = float(re.search(r"timeout in (\d+\.\d+)s", check["result"])[1])
        self.assertLess(elapsed, 2.0)
        self.assertIn("limit 1s; process group killed", check["result"])
        # The script would have written the file 3 s after it started.
        time.sleep(max(0.0, 4.0 - elapsed - (time.monotonic() - started)))
        self.assertFalse(late.exists(), "the killed process group wrote the file")

    def test_a_command_that_cannot_start_is_not_run(self):
        self.policy(("missing", "no-such-binary-xyz --flag"))
        result = self.round()
        self.assertEqual(result["dispatcher_verify"]["status"], "fail")
        check = self.observed()[-1]["checks"][0]
        self.assertEqual(check["status"], "not-run")
        self.assertIn("not run:", check["result"])
        self.assertEqual(result["dispatcher_verify"]["required_failed"], ["missing"])
        self.assertTrue(self.observed()[-1]["unverified"][0].startswith("missing: not run:"))

    def test_a_dirty_worktree_is_noted(self):
        self.policy(("unit", "python -c print(1)"))
        self.adapter("recorder", leave_dirty=True)
        result = self.round()
        self.assertTrue(result["dispatcher_verify"]["dirty"])
        record = self.observed()[-1]
        self.assertTrue(record["dirty"])
        self.assertEqual(record["dirty_paths"], ["wip.txt"])

    def test_controller_variables_and_tokens_do_not_reach_the_command(self):
        os.environ["CONTINUITY_CONTROLLER_TOKEN"] = "secret-token"
        os.environ["SOME_API_TOKEN"] = "also-secret"
        os.environ["CONTINUITY_ASSIGNEE"] = "worker"
        script = self.tmp / "probe.py"
        script.write_text(
            "import os\n"
            "print(sorted(k for k in os.environ if k.startswith('CONTINUITY') or 'TOKEN' in k))\n"
        )
        self.policy(("env", f"{sys.executable} {shlex.quote(str(script))}"))
        self.round()
        self.assertEqual(self.observed()[-1]["checks"][0]["output_tail"].strip(), "[]")

    def test_output_is_bounded_and_the_record_fits_the_ledger(self):
        noisy = f"{sys.executable} -c 'print(\"x\" * 10000)'"
        self.policy(*[(f"c{i}", noisy) for i in range(vg.MAX_VERIFY)])
        self.round()
        record = self.observed()[-1]
        self.assertEqual(len(record["checks"]), vg.MAX_VERIFY)
        for check in record["checks"]:
            self.assertLessEqual(len(check["output_tail"].encode()), dispatcher_verify.MAX_OUTPUT_TAIL)
        self.assertLessEqual(len(json.dumps(record).encode()), dispatcher_verify.RECORD_LIMIT)
        self.assertTrue(all(c["output_tail"] for c in record["checks"]))


class RecordSizeTests(unittest.TestCase):
    """12-22: a branch with 783 changed files and one finding never finished here."""

    def fit(self, files=(), findings=(), tail="x" * 2048, **extra):
        done = []
        record = {
            "checks": [{"name": "ci", "status": "pass", "output_tail": tail}],
            "diagnostics": [{"id": "a", "message": m} for m in findings],
            "diagnostics_changed_files": list(files),
            **extra,
        }
        # A daemon thread: a loop that never ends fails the test, not the suite.
        thread = threading.Thread(
            target=lambda: done.append(dispatcher_verify._fit(record)), daemon=True
        )
        thread.start()
        thread.join(5)
        self.assertTrue(done, "_fit did not end")
        return done[0]

    def size(self, record):
        return len(json.dumps(record, ensure_ascii=False).encode())

    def test_many_changed_files_are_cut_before_findings_and_output(self):
        files = [f"packages/client/src/screens/{n:04d}/index.tsx" for n in range(900)]
        record = self.fit(files, ["the migration has no number"])
        self.assertLessEqual(self.size(record), dispatcher_verify.RECORD_LIMIT)
        self.assertEqual(record["diagnostics_changed_files_total"], 900)
        kept = record["diagnostics_changed_files"]
        self.assertEqual(kept, files[: len(kept)])
        self.assertEqual(record["diagnostics"][0]["message"], "the migration has no number")
        self.assertEqual(len(record["checks"][0]["output_tail"]), 2048)

    def test_a_small_record_is_left_alone(self):
        record = self.fit(["a.py"], ["short"])
        self.assertEqual(record["diagnostics_changed_files"], ["a.py"])
        self.assertNotIn("diagnostics_changed_files_total", record)

    def test_it_ends_even_when_nothing_left_to_cut_is_enough(self):
        for message in ("", "m", "m" * 50):
            record = self.fit((), [message], dirty_paths=["d" * 40000])
            self.assertGreater(self.size(record), dispatcher_verify.RECORD_LIMIT)


class VerifyFlagTests(DispatcherVerifyBase):
    def test_first_dispatch_and_fresh_start_include_explicit_continuation_only(self):
        from continuity_plane.agent_tools import _run_cli

        self.assertNotIn("## Continuation", self.dispatch(dry_run=True)["command"][-1])
        parameters = {"task_id": "task", "model": "recorder", "dry_run": True,
                      "continuation": "Read git log first."}
        preview = _run_cli("worker.dispatch", parameters, "sample", str(self.root))
        self.assertIn("## Continuation\n\nRead git log first.", preview["command"][-1])
        self.round()
        preview = self.dispatch(dry_run=True, fresh=True, continuation="Keep progress.")
        self.assertIn("## Continuation\n\nKeep progress.", preview["command"][-1])

    def test_verify_needs_the_controller_and_replaces_the_policy(self):
        self.policy(("unit", "python -c 'import sys; sys.exit(1)'"))
        self.lease()
        verify = "unit=python -c print(1)"
        with self.assertRaisesRegex(ValueError, "owner does not match"):
            self.dispatch(verify=[verify])
        with self.assertRaisesRegex(ValueError, "token is required"):
            self.dispatch(verify=[verify], controller="ctl")
        with self.assertRaisesRegex(ValueError, "token does not match"):
            self.dispatch(verify=[verify], controller="ctl", controller_token="wrong-token-000000")
        self.assertFalse(self.runs.exists())
        result = self.dispatch(verify=[verify], **CONTROLLER)
        verify = result["dispatcher_verify"]
        self.assertEqual((verify["status"], verify["source"]), ("pass", "job"))
        self.assertEqual([c["name"] for c in self.observed()[-1]["checks"]], ["unit"])
        recorded = self.attempts()[-1]["verify"]
        self.assertEqual(recorded, [{"name": "unit", "command": "python -c print(1)",
                                     "timeout_seconds": vg.DEFAULT_TIMEOUT_SECONDS,
                                     "required": True}])
        self.assertEqual(self.events("worker.verification-recorded")[-1]["source"], "job")

    def test_a_resume_reuses_the_recorded_commands(self):
        self.policy(("unit", "python -c 'import sys; sys.exit(1)'"))
        self.lease()
        self.dispatch(verify=["unit=python -c print(1)"], **CONTROLLER)
        recorded = self.attempts()[-1]["verify"]
        second = self.round(resume=True, **CONTROLLER)
        self.assertEqual(self.attempts()[-1]["verify"], recorded)
        self.assertEqual(second["dispatcher_verify"]["source"], "job")
        self.assertEqual(second["dispatcher_verify"]["status"], "pass")

    def test_cli_verify_checks_the_token_before_starting(self):
        self.lease()
        code, out, err = self.entry(
            "worker", "dispatch", *self.common("--task-id", "task", "--model", "recorder",
                                               "--verify", "unit=python -c print(1)",
                                               "--controller", "ctl")
        )
        self.assertEqual(code, 2)
        self.assertIn("token is required", json.loads(err)["message"])
        code, out, err = self.entry(
            "worker", "dispatch", *self.common("--task-id", "task", "--model", "recorder",
                                               "--verify", "Bad Name=python", **CONTROLLER)
        )
        self.assertEqual(code, 2)
        self.assertIn("NAME=COMMAND", json.loads(err)["message"])
        self.assertFalse(self.runs.exists())
        code, out, err = self.entry(
            "worker", "dispatch", *self.common("--task-id", "task", "--model", "recorder",
                                               "--verify", "unit=python -c print(1)",
                                               "--dry-run", **CONTROLLER)
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["verify"][0]["name"], "unit")


class VerifyFailuresGateTests(DispatcherVerifyBase):
    def three_failing_rounds(self):
        self.policy(("unit", "python -c 'import sys; sys.exit(1)'"))
        for _ in range(3):
            self.round()
        records = self.observed()
        self.assertEqual(len(records), 3)
        self.assertEqual(len({r["commit"] for r in records}), 3)
        return records

    def test_observe_warns_and_starts_the_attempt(self):
        self.three_failing_rounds()
        preview = self.dispatch(resume=True, dry_run=True)
        gate = preview["verify_failures"]
        self.assertEqual((gate["mode"], gate["threshold"]), ("observe", 3))
        self.assertIn("observe mode", gate["warning"])
        self.assertNotIn("forced", gate)
        self.assertEqual(self.events("dispatch.verify-failures-warning"), [])
        self.round(resume=True)
        self.assertIn("warning", self.attempts()[-1]["verify_failures"])
        self.assertEqual(len(self.runs.read_text().splitlines()), 4)
        warned = self.events("dispatch.verify-failures-warning")
        self.assertEqual(len(warned), 1)
        self.assertEqual(len(warned[0]["records"]), 3)
        self.assertEqual(self.events("dispatch.verify-failures-refused"), [])

    def test_enforce_refuses_unless_forced_with_a_reason(self):
        self.three_failing_rounds()
        self.lease()
        self.mode("enforce")
        error = self.refused(resume=True, **CONTROLLER)
        self.assertEqual(error.details["failed_gate"], "verify_failures")
        self.assertEqual(error.details["reason"], "three-failing-commits")
        self.assertEqual(error.details["mode"], "enforce")
        self.assertEqual(len(error.details["records"]), 3)
        message = str(error)
        self.assertIn("verify-failures gate", message)
        self.assertIn("--force --force-reason", message)
        self.assertIn("worker handoff --project-id sample --task-id task --to-model MODEL", message)
        self.assertIn("(configured: recorder)", message)
        self.assertIn("no worker started", message)
        self.assertEqual(len(self.runs.read_text().splitlines()), 3)
        refused = self.events("dispatch.verify-failures-refused")
        self.assertEqual(len(refused), 1)
        error = self.refused(resume=True, force=True, **CONTROLLER)
        self.assertEqual(error.details["reason"], "force-reason-missing")
        preview = self.dispatch(resume=True, dry_run=True, force=True, force_reason="preview", **CONTROLLER)
        self.assertTrue(preview["verify_failures"]["forced"])
        self.assertEqual(self.events("dispatch.verify-failures-forced"), [])
        self.round(resume=True, force=True, force_reason="the lint rule was wrong; fixed on main", **CONTROLLER)
        gate = self.attempts()[-1]["verify_failures"]
        self.assertEqual(gate["force_reason"], "the lint rule was wrong; fixed on main")
        self.assertEqual(gate["mode"], "enforce")
        forced = self.events("dispatch.verify-failures-forced")
        self.assertEqual(len(forced), 1)
        self.assertEqual(forced[0]["force_reason"], "the lint rule was wrong; fixed on main")
        self.assertEqual(len(self.runs.read_text().splitlines()), 4)

    def test_a_forced_fresh_dispatch_is_the_other_way_forward(self):
        self.three_failing_rounds()
        self.lease()
        self.mode("enforce")
        self.refused(resume=True, **CONTROLLER)
        result = self.dispatch(fresh=True, force=True, force_reason="start over with a new approach", **CONTROLLER)
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(self.attempts()[-1]["verify_failures"]["forced"])
        self.assertEqual(len(self.runs.read_text().splitlines()), 4)

    def test_a_handoff_is_not_blocked(self):
        self.three_failing_rounds()
        self.lease()
        self.mode("enforce")
        self.adapter("second")
        from continuity_plane.worker_dispatch import model_handoff

        result = model_handoff(self.root, data_root=self.data, project_id="sample",
                               task_id="task", to_model="second", **CONTROLLER)
        self.assertEqual(result["status"], "completed", result)
        self.assertNotIn("verify_failures", result)
        self.assertEqual(len(self.runs.read_text().splitlines()), 4)

    def test_three_failures_at_one_commit_or_a_pass_break_the_run(self):
        records = self.three_failing_rounds()
        same = [{**r, "commit": records[0]["commit"]} for r in records]
        self.assertEqual(dispatcher_verify.failing_commits({"verification_records": same}), [])
        mixed = [{**records[0], "checks": [passing()]}] + records[1:]
        self.assertEqual(dispatcher_verify.failing_commits({"verification_records": mixed}), [])
        declared = [{**r, "authority": "executor-declared-evidence"} for r in records]
        self.assertEqual(dispatcher_verify.failing_commits({"verification_records": declared}), [])
        self.assertEqual(dispatcher_verify.failing_commits({"verification_records": records}), records)

    def test_off_mode_does_not_look(self):
        self.three_failing_rounds()
        self.lease()
        self.mode("off")
        preview = self.dispatch(resume=True, dry_run=True, **CONTROLLER)
        self.assertEqual(preview["verify_failures"]["mode"], "off")
        self.assertNotIn("warning", preview["verify_failures"])
        self.round(resume=True, **CONTROLLER)
        self.assertEqual(self.events("dispatch.verify-failures-warning"), [])

    def test_enforce_completion_passes_once_a_passing_record_exists(self):
        self.three_failing_rounds()
        self.lease()
        self.mode("enforce")
        tip = git(self.worktree, "rev-parse", "HEAD")
        with self.assertRaises(CollaborationRegistryError) as caught:
            update_task(self.data, project_id="sample", task_id="task", commit=tip,
                        status="completed", actor="ctl", controller_token=TOKEN)
        self.assertEqual(caught.exception.details["failed_gate"], "verification_gate")
        self.assertIn("verification failed at", str(caught.exception))
        self.policy(("unit", "python -c print(1)"))
        self.round(resume=True, force=True, force_reason="checks fixed on main", **CONTROLLER)
        tip = git(self.worktree, "rev-parse", "HEAD")
        update_task(self.data, project_id="sample", task_id="task", commit=tip,
                    status="completed", actor="ctl", controller_token=TOKEN)
        self.assertEqual(self.task()["status"], "completed")
        self.assertEqual(self.details()["completion_gate"]["outcome"], "clean")

    def test_cli_reports_the_gate_as_json(self):
        self.three_failing_rounds()
        self.lease()
        self.mode("enforce")
        code, out, err = self.entry("worker", "resume", *self.common("--task-id", "task", **CONTROLLER))
        self.assertEqual(code, 2)
        error = json.loads(err)
        self.assertEqual(error["failed_gate"], "verify_failures")
        self.assertEqual(error["reason"], "three-failing-commits")
        self.assertEqual(len(error["records"]), 3)
        self.assertEqual(error["configured_models"], ["recorder"])
        self.assertIn("--to-model MODEL", error["handoff_command"])


class StampDisplayTests(DispatcherVerifyBase):
    def report(self, text="Done. 1 passed."):
        update_task(self.data, project_id="sample", task_id="task", report={"text": text})

    def test_worker_report_and_task_show_carry_the_stamp(self):
        self.policy(("unit", "python -c print(1)"))
        self.round()
        self.report()
        code, out, err = self.entry("report", "task", "--data-root", str(self.data), "--project-id", "sample")
        self.assertEqual(code, 0, err)
        self.assertIn("verification: 1/1 checks passed (dispatcher)", out)
        # Paged reads carry the report itself; the stamp is on the summary page.
        code, out, err = self.entry("report", "task", "--data-root", str(self.data), "--project-id", "sample", "--offset", "5")
        self.assertNotIn("verification:", out)
        self.assertTrue(out.endswith("\n 1 passed."), out)
        code, out, err = self.entry("report", "task", "--data-root", str(self.data), "--project-id", "sample", "--full")
        self.assertEqual(out, "Done. 1 passed.")
        code, out, err = self.entry("collaboration", "task", "show", *self.common("--task-id", "task"))
        self.assertEqual(code, 0, err)
        shown = json.loads(out)["verification"]
        self.assertEqual(shown["state"], "dispatcher")
        self.assertEqual(shown["by"], "dispatcher")
        self.assertEqual(shown["summary"], "1/1 checks passed (dispatcher)")

    def test_running_is_shown_until_the_record_lands(self):
        self.policy(("unit", "python -c print(1)"))
        self.round()
        self.report()
        job = self.attempts()[-1]
        path = Path(job["job_dir"]) / "job.json"
        document = json.loads(path.read_text())
        document["verification"] = {"status": "running", "commit": "a" * 40, "commands": 3,
                                    "at": "2026-12-02T00:00:00+00:00"}
        path.write_text(json.dumps(document))
        code, out, err = self.entry("report", "task", "--data-root", str(self.data), "--project-id", "sample")
        self.assertEqual(code, 0, err)
        self.assertIn("verification: running (3 commands at aaaaaaaaaaaa, started 2026-12-02T00:00:00+00:00)", out)
        state = dispatcher_verify.report_state(self.data, "sample", "task")
        self.assertEqual(state["state"], "running")
        self.assertEqual(state["job_id"], job["job_id"])

    def test_a_job_whose_runner_is_gone_is_not_shown_as_in_flight(self):
        self.policy(("unit", "python -c print(1)"))
        self.round()
        job = self.attempts()[-1]
        path = Path(job["job_dir"]) / "job.json"
        document = json.loads(path.read_text())
        dead = subprocess.Popen([sys.executable, "-c", ""])
        dead.wait()
        for status, said in (("queued", "stopped while queued"),
                             ("running", "stopped while its verify commands ran")):
            document["verification"] = {"status": status, "commit": "a" * 40, "commands": 3,
                                        "at": "2026-12-02T00:00:00+00:00"}
            for pid, state in ((os.getpid(), status), (dead.pid, "none")):
                with self.subTest(status=status, state=state):
                    document.update(runner_pid=pid, runner_identity=None, runner_host=None)
                    path.write_text(json.dumps(document))
                    shown = dispatcher_verify.report_state(self.data, "sample", "task")
                    self.assertEqual(shown["state"], state, shown)
            self.assertIn(f"job {job['job_id']} {said}", shown["summary"])

    def test_a_closed_stderr_does_not_stop_a_run_that_cannot_lock(self):
        stream = mock.Mock()
        stream.write.side_effect = BrokenPipeError
        entered = []
        with mock.patch.object(dispatcher_verify, "fcntl", None), \
                mock.patch.object(dispatcher_verify.sys, "stderr", stream), \
                dispatcher_verify._closing_turn(self.data, {}, lambda _other: None):
            entered.append(True)
        self.assertEqual((entered, stream.write.called), ([True], True))

    def test_a_declared_record_is_stamped_as_executor_evidence(self):
        update_task(self.data, project_id="sample", task_id="task", commit="a" * 40,
                    verification_data={"commit": "a" * 40, "actor": "worker",
                                       "checks": [passing()], "unverified": []})
        state = dispatcher_verify.report_state(self.data, "sample", "task")
        self.assertEqual((state["state"], state["summary"]), ("executor", "1/1 checks passed (executor)"))
        code, out, err = self.entry("collaboration", "task", "show", *self.common("--task-id", "task"))
        self.assertEqual(json.loads(out)["verification"]["state"], "executor")

    def test_mcp_worker_report_surfaces_the_stamp(self):
        from continuity_plane import agent_tools

        self.policy(("unit", "python -c print(1)"))
        self.round()
        self.report()
        with mock.patch.dict(os.environ, {"CONTINUITY_DATA_ROOT": str(self.data)}):
            value = agent_tools.handle(
                "continuity_worker_report", {"project_id": "sample", "task_id": "task"}
            )
        self.assertEqual(value["verification"], "1/1 checks passed (dispatcher)")


# A process that takes its turn, starts a long-lived command like a verify
# command would, and leaves when told to.
TURN_TAKER = """
import subprocess, sys
from continuity_plane import dispatcher_verify as dv
data, name, log = sys.argv[1:4]
dv.LOCK_POLL_SECONDS = 0.01
def note(text):
    with open(log, "a") as handle:
        handle.write(text + chr(10))
waiting = lambda other: print("waiting", other.get("job_id"), flush=True)
with dv._closing_turn(data, {"job_id": name}, waiting):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             stdout=subprocess.DEVNULL)
    note("in " + name)
    print("held", child.pid, flush=True)
    sys.stdin.readline()
    child.kill()
    note("out " + name)
"""


@unittest.skipIf(dispatcher_verify.fcntl is None, "flock is POSIX-only")
class ClosingTurnTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.log = self.data / "turns.log"

    def taker(self, name):
        process = subprocess.Popen(
            [sys.executable, "-c", TURN_TAKER, str(self.data), name, str(self.log)],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        watchdog = threading.Timer(60, process.kill)
        watchdog.start()

        def stop():
            watchdog.cancel()
            process.kill()
            process.communicate()

        self.addCleanup(stop)
        return process

    def read_until(self, process, start):
        while True:
            line = process.stdout.readline().strip()
            self.assertTrue(line, f"the process ended before printing {start!r}")
            if line.startswith(start):
                return line

    def test_two_processes_take_turns(self):
        first = self.taker("job-a")
        self.read_until(first, "held")
        second = self.taker("job-b")
        self.read_until(second, "waiting job-a")
        self.assertEqual(self.log.read_text().splitlines(), ["in job-a"])
        first.communicate("\n", timeout=30)
        self.read_until(second, "held")
        second.communicate("\n", timeout=30)
        self.assertEqual(
            self.log.read_text().splitlines(),
            ["in job-a", "out job-a", "in job-b", "out job-b"],
        )

    def test_a_killed_holder_ends_the_wait_even_while_its_command_lives(self):
        first = self.taker("job-a")
        orphan = int(self.read_until(first, "held").split()[1])
        self.addCleanup(os.kill, orphan, signal.SIGKILL)
        second = self.taker("job-b")
        self.read_until(second, "waiting job-a")
        first.kill()
        first.wait(timeout=30)
        self.read_until(second, "held")
        os.kill(orphan, 0)  # still running: it never held the lock
        second.communicate("\n", timeout=30)

    def test_without_a_lock_file_nothing_queues(self):
        blocker = self.data / "file"
        blocker.write_text("x")
        told = []
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            with dispatcher_verify._closing_turn(blocker, {}, told.append):
                with dispatcher_verify._closing_turn(blocker, {}, told.append):
                    self.assertEqual(told, [])
        lines = log.getvalue().splitlines()
        self.assertEqual(len(lines), 2, lines)  # one for each turn taken
        self.assertIn("verify commands run without queueing", lines[0])

    @unittest.skipIf(dispatcher_verify.fcntl is None, "flock is POSIX-only")
    def test_a_file_system_that_cannot_lock_is_said_once(self):
        log = io.StringIO()
        refused = OSError(errno.ENOLCK, "no locks available")
        with mock.patch.object(dispatcher_verify.fcntl, "flock", side_effect=refused), \
                contextlib.redirect_stderr(log):
            with dispatcher_verify._closing_turn(self.data, {}, self.fail):
                pass
        self.assertEqual(len(log.getvalue().splitlines()), 1, log.getvalue())
        self.assertIn("no locks available", log.getvalue())


@unittest.skipIf(dispatcher_verify.fcntl is None, "flock is POSIX-only")
class QueuedRunTests(DispatcherVerifyBase):
    """One card's commit verified again while another job holds the turn."""

    def setUp(self):
        super().setUp()
        self.ran = self.tmp / "ran.txt"
        self.command = f"{sys.executable} -c \"open({str(self.ran)!r}, 'a').write('x')\""
        self.policy(("unit", self.command))
        self.round()
        # Another time limit, so the first round's pass is not simply reused.
        self.policy(("unit", self.command, 30))
        self.tip = git(self.worktree, "rev-parse", "HEAD")

    def again(self, **job):
        """after_job once more for the card's own, latest job."""
        return dispatcher_verify.after_job(
            {**self.attempts()[-1], **job},
            {"observed_cwd": str(self.worktree), "status": "completed"},
            {"status": "ok", "verified": [self.tip]},
        )

    def queued(self, meanwhile, **job):
        """Run `again` behind another job; `meanwhile()` happens while it waits."""
        turn = dispatcher_verify._closing_turn(
            self.data, {"job_id": "job-ahead", "task_id": "elsewhere"}, self.fail
        )
        turn.__enter__()
        held = [turn]
        seen = []
        mark = dispatcher_verify._mark

        def release():
            if held:
                held.pop().__exit__(None, None, None)

        def watched(job_document, **state):
            mark(job_document, **state)
            if state.get("status") == "queued" and held:
                seen.append(dispatcher_verify.report_state(self.data, "sample", "task"))
                meanwhile()
                release()

        self.addCleanup(release)
        with mock.patch.object(dispatcher_verify, "_mark", watched), \
                mock.patch.object(dispatcher_verify, "LOCK_POLL_SECONDS", 0.01):
            return self.again(**job), seen

    def child_of_tip(self):
        tree = git(self.worktree, "rev-parse", "HEAD^{tree}")
        return git(self.worktree, "commit-tree", tree, "-p", "HEAD", "-m", "later")

    def assert_skipped(self, out, reason):
        self.assertEqual(out["status"], "skipped", out)
        self.assertIn(reason, out["reason"])
        # Neither a run nor a record: a skip is never a pass.
        self.assertEqual(self.ran.read_text(), "x")
        self.assertEqual(len(self.observed()), 1)
        marker = json.loads((Path(self.attempts()[-1]["job_dir"]) / "job.json").read_text())
        self.assertEqual(marker["verification"]["status"], "skipped")
        self.assertIn(reason, self.events("worker.verification-skipped")[-1]["reason"])

    def test_the_wait_is_visible_and_the_run_follows(self):
        out, seen = self.queued(lambda: None)
        self.assertEqual(out["status"], "pass")
        self.assertEqual(self.ran.read_text(), "xx")
        self.assertEqual(seen[0]["state"], "queued")
        self.assertEqual(seen[0]["waiting_for"]["job_id"], "job-ahead")
        self.assertIn("waiting for job job-ahead of card elsewhere", seen[0]["summary"])

    def test_a_stalled_or_unknown_holder_leaves_a_gap_and_tells_the_controller(self):
        from continuity_plane.collaboration_inbox import list_messages

        self.lease()
        for holder in ({"job_id": "ahead"}, {}):
            with dispatcher_verify._closing_turn(self.data, holder, self.fail), \
                    mock.patch.object(dispatcher_verify, "TURN_STALL_SECONDS", 0), \
                    mock.patch.object(dispatcher_verify, "LOCK_POLL_SECONDS", 0):
                out = self.again()
            self.assertEqual(out["status"], "not-verified")
            self.assertIn(holder.get("job_id", "unknown"), out["reason"])
            self.assertTrue(vg.completion_gaps({"commit": self.tip}, self.details()))
            self.assertEqual(self.ran.read_text(), "x")
            self.assertEqual(dispatcher_verify.report_state(self.data, "sample", "task")["summary"],
                             out["reason"])
        self.assertEqual(len(list_messages(self.data, project_id="sample", recipient="ctl")), 2)

    def test_waiters_measure_observed_progress_not_the_wall_clock(self):
        ticks = []
        def advance(_):
            ticks.append(1)
            if len(ticks) == 2:
                progress(1)

        with dispatcher_verify._closing_turn(self.data, {"job_id": "ahead"}, self.fail) as progress, \
                mock.patch.object(dispatcher_verify.time, "monotonic", lambda: len(ticks) * 2200), \
                mock.patch.object(dispatcher_verify.time, "time", side_effect=AssertionError), \
                self.assertRaisesRegex(dispatcher_verify._NotVerified, "ahead"), \
                dispatcher_verify._closing_turn(self.data, {}, lambda other: None, sleep=advance):
            self.fail("no second turn")
        self.assertEqual(len(ticks), 4)

    def test_waiting_is_not_counted_against_the_time_limit(self):
        self.policy(("unit", "true", 1))
        out, _ = self.queued(lambda: time.sleep(1.2))
        self.assertEqual(out["status"], "pass", out)
        self.assertEqual(self.observed()[-1]["checks"][0]["timeout_seconds"], 1)

    def test_the_job_ahead_verified_the_same_commit(self):
        slow = (
            f"{sys.executable} -c \"import time; open({str(self.ran)!r}, 'a').write('s'); "
            "time.sleep(1)\""
        )
        self.policy(("unit", slow))
        results = {}
        first = threading.Thread(target=lambda: results.update(first=self.again()))
        first.start()
        deadline = time.monotonic() + 30
        while self.ran.read_text() == "x" and time.monotonic() < deadline:
            time.sleep(0.01)
        with mock.patch.object(dispatcher_verify, "LOCK_POLL_SECONDS", 0.01):
            second, _ = self.verified()
        first.join(30)
        self.assertEqual(self.ran.read_text(), "xs")
        self.assertEqual((results["first"]["status"], second["status"]), ("pass", "pass"))
        self.assertEqual(second["reused_from"]["task_id"], "task")

    def test_the_card_reports_a_later_commit(self):
        later = self.child_of_tip()
        out, _ = self.queued(
            lambda: update_task(self.data, project_id="sample", task_id="task", commit=later)
        )
        self.assert_skipped(out, f"the card now reports commit {later[:12]}")

    def test_a_card_that_already_reported_a_later_commit_does_not_queue(self):
        later = self.child_of_tip()
        update_task(self.data, project_id="sample", task_id="task", commit=later)
        self.assert_skipped(self.again(), f"the card now reports commit {later[:12]}")

    def test_a_commit_from_an_earlier_round_on_the_card_still_runs(self):
        update_task(
            self.data, project_id="sample", task_id="task",
            commit=git(self.worktree, "rev-parse", "HEAD^"),
        )
        self.assertEqual(self.again()["status"], "pass")
        self.assertEqual(self.ran.read_text(), "xx")

    def test_the_card_branch_moved_on(self):
        later = self.child_of_tip()

        def advance():
            git(self.worktree, "checkout", "-q", "--detach")
            git(self.worktree, "update-ref", "refs/heads/task", later)

        out, _ = self.queued(advance)
        self.assert_skipped(out, f"the card's branch task moved on to {later[:12]}")

    def test_the_checkout_moved_on(self):
        out, _ = self.queued(
            lambda: git(self.worktree, "commit", "-q", "--allow-empty", "-m", "next round")
        )
        self.assert_skipped(out, f"the worker checkout moved on from {self.tip[:12]}")

    def test_the_checkout_was_edited_while_waiting(self):
        out, _ = self.queued(lambda: (self.worktree / "wip.txt").write_text("next round\n"))
        self.assert_skipped(out, "the worker checkout was edited after the job ended")

    def test_the_card_was_sent_back_to_queued(self):
        self.assertEqual(self.attempts()[-1]["round_start"]["card_status"], "active")
        out, _ = self.queued(
            lambda: update_task(self.data, project_id="sample", task_id="task", status="queued")
        )
        self.assert_skipped(out, "the card was sent back to queued")

    def committed(self, when):
        """An empty commit stamped `when` seconds from now; the earlier HEAD."""
        start = git(self.worktree, "rev-parse", "HEAD")
        stamp = f"@{int(time.time()) + when} +0000"
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": stamp}):
            git(self.worktree, "commit", "-q", "--allow-empty", "-m", "moved")
        self.tip = git(self.worktree, "rev-parse", "HEAD")
        return start

    def review(self, start):
        return self.again(
            task_mode="review",
            round_start={"head": start},
            dispatched_at=datetime.now(timezone.utc).isoformat(),
        )

    def test_a_review_runs_a_late_commit_nobody_verified(self):
        # The incident: the author's run saw the old HEAD while its card named a
        # newer commit, which was fast-forwarded in only while the review ran.
        old = self.tip
        before = f"@{int(time.time()) - 600} +0000"  # committed before the review
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": before}):
            late = self.child_of_tip()
        update_task(self.data, project_id="sample", task_id="task", commit=late)
        self.assert_skipped(self.again(), f"the card now reports commit {late[:12]}")
        git(self.worktree, "merge", "-q", "--ff-only", late)
        self.tip = late
        out = self.review(old)
        self.assertEqual(out["status"], "pass", out)
        self.assertNotIn("reused_from", out)
        self.assertEqual(self.ran.read_text(), "xx")
        self.assertEqual(self.observed()[-1]["commit"], late)

    def test_a_review_reuses_a_pass_at_a_commit_that_arrived_while_it_ran(self):
        start = self.committed(-600)
        self.assertEqual(self.again()["status"], "pass")
        out = self.review(start)
        self.assertEqual(out["status"], "pass", out)
        self.assertIn("reused_from", out)
        self.assertEqual(self.ran.read_text(), "xx")  # the review ran nothing

    def test_a_review_answers_for_a_commit_made_after_it_began(self):
        start = self.committed(0)
        self.assertEqual(self.review(start)["status"], "pass")
        self.assertEqual(self.ran.read_text(), "xx")


class ClosingTests(DispatcherVerifyBase):
    def setUp(self):
        super().setUp()
        self.output = self.tmp / "ran"
        self.count = f"{sys.executable} -c \"import os; open({str(self.output)!r},'a').write(os.getcwd())\""
        self.policy(("unit", self.count))
        self.round()
        self.job = self.attempts()[0]
        self.path = Path(self.job["job_dir"]) / "job.json"
        self.lease()

    def invoke(self, action="verify", *extra, **options):
        return self.entry("worker", action, *self.common("--task-id", "task", *extra,
                                                        **{**CONTROLLER, **options}))

    def verify(self):
        code, out, err = self.invoke()
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_rerun_reserves_the_card_and_runs_again_in_the_same_worktree(self):
        original = dispatcher_verify.run_check
        def competing(*args, **kwargs):
            code, _, err = self.invoke()
            self.assertEqual(code, 2)
            self.assertIn("reservation", err)
            return original(*args, **kwargs)

        with mock.patch.object(dispatcher_verify, "run_check", competing):
            self.assertEqual(self.verify()["status"], "pass")
        self.assertEqual(self.verify()["status"], "pass")
        self.assertEqual(self.output.read_text(), str(self.worktree) * 3)

    def test_a_late_copy_cannot_overwrite_a_newer_failure(self):
        gate = self.tmp / "gate"
        self.policy(("unit", f"test ! -e {gate}"))
        self.assertEqual(self.verify()["status"], "pass")
        self.assertIn("reused_from", self.verified()[0])
        old = _load_ledger(self.data, "sample")["task_details"]["other"]["verification_records"][-1]
        gate.touch()
        self.assertEqual(self.verify()["status"], "fail")
        with self.assertRaisesRegex(ValueError, "newer"):
            dispatcher_verify.record_dispatcher_verification(self.data, "sample", "other", old)
        details = _load_ledger(self.data, "sample")["task_details"]["other"]
        self.assertTrue(vg.completion_gaps({"commit": old["commit"]}, details))
        self.assertEqual(self.verified()[0]["status"], "fail")

    def test_refuse_missing_dirty_moved_or_unfinished(self):
        for fields, message in (({"worktree": ""}, "missing"), ({"project_id": "foreign"}, "belong"),
                                ({"job_status": None, "status": None}, "finished")):
            self.path.write_text(json.dumps({**self.job, **fields}))
            self.assertIn(message, self.invoke()[2])
        self.path.write_text(json.dumps(self.job))
        git(self.worktree, "config", "status.showUntrackedFiles", "no")
        hidden = self.worktree / "hidden"
        hidden.touch()
        self.assertIn("clean", self.invoke()[2])
        hidden.unlink()
        git(self.worktree, "commit", "--allow-empty", "-qm", "moved")
        self.assertIn("HEAD", self.invoke()[2])

    def test_dirty_or_moved_after_first_command_stops_the_run(self):
        self.policy(("edit", "touch dirty"), ("restore", "rm dirty"))
        self.assertEqual(self.verify()["status"], "not-verified")
        (self.worktree / "dirty").unlink()
        self.policy(("move", "git checkout -q --detach HEAD^"))
        self.assertEqual(self.verify()["status"], "not-verified")

    def test_verify_stop_requires_the_controller_and_a_finished_job_in_this_project(self):
        self.assertIn("token", self.invoke("verify-stop", controller_token="wrong")[2])
        self.assertIn("no running closing", self.invoke("verify-stop")[2])
        for fields, reason in (({"status": None, "job_status": None}, "finished"),
                               ({"project_id": "other"}, "belong")):
            self.path.write_text(json.dumps({**self.job, **fields, "verification": {"status": "running"}}))
            self.assertIn(reason, self.invoke("verify-stop")[2])

    def test_stop_between_final_check_and_recording_cannot_be_overwritten(self):
        original = dispatcher_verify._mark
        def stop_before_record(job, **state):
            if state["status"] == "recording":
                code, out, err = self.invoke("verify-stop", "--wait-seconds", "0")
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["status"], "pending")
                self.assertTrue(self.attempts()[0]["verification"]["stop_requested"])
            original(job, **state)

        with mock.patch.object(dispatcher_verify, "_mark", stop_before_record), \
                mock.patch.object(os, "killpg") as kill:
            self.assertEqual(self.verify()["reason"], dispatcher_verify.STOPPED)
            kill.assert_not_called()
        self.assertEqual(self.observed()[-1]["checks"][0]["status"], "not-run")
        self.assertEqual(self.attempts()[0]["verification"]["reason"], dispatcher_verify.STOPPED)
        self.assertEqual(self.verify()["status"], "pass")

    def test_only_the_supervisor_ends_its_own_mock_child_for_both_check_types(self):
        original = subprocess.Popen
        for kind in ("verify", "check"):
            name = "name" if kind == "verify" else "id"
            (self.root / vg.POLICY_FILE).write_text(f'[[{kind}]]\n{name}="unit"\ncommand="mock-child"\n')
            git(self.root, "commit", "-qam", kind)
            started = threading.Event()
            child = mock.Mock(pid=999999, returncode=-9)
            def communicate(timeout):
                if not started.is_set():
                    started.set()
                    deadline = time.monotonic() + 5
                    while not self.attempts()[0]["verification"].get("stop_requested"):
                        if time.monotonic() > deadline:
                            raise AssertionError("no stop request")
                        time.sleep(0.01)
                    raise subprocess.TimeoutExpired("mock-child", timeout)
                return b"", None

            child.communicate.side_effect = communicate
            def spawn(argv, **options):
                return child if argv == ["mock-child"] else original(argv, **options)

            results = []
            def supervise():
                results.append(dispatcher_verify.after_job(
                    {**self.job, "rerun": True}, {}, {"verified": [self.job["verification"]["commit"]]},
                ))

            with mock.patch.object(subprocess, "Popen", spawn), mock.patch.object(os, "killpg") as kill:
                thread = threading.Thread(target=supervise)
                thread.start()
                self.assertTrue(started.wait(5))
                code, out, err = self.invoke("verify-stop", "--wait-seconds", "3")
                thread.join(5)
                self.assertEqual(code, 0, err)
                self.assertEqual(json.loads(out)["status"], "stopped")
                self.assertEqual(results[0]["reason"], dispatcher_verify.STOPPED)
                kill.assert_called_once_with(child.pid, signal.SIGKILL)

    def test_registered_check_guard_and_empty_selection(self):
        policy = self.root / vg.POLICY_FILE
        for paths, expected in ((['absent/**'], "none"), ([], "not-verified")):
            policy.write_text(f'[[check]]\nid="edit"\ncommand="touch dirty"\npaths={json.dumps(paths)}\n')
            git(self.root, "commit", "-qam", "check")
            self.assertEqual(self.verify()["status"], expected)
            self.assertEqual(self.attempts()[0]["verification"]["status"], expected)

    def test_rerun_without_policy_clears_the_old_panel_result(self):
        self.policy()
        self.assertEqual(self.verify()["status"], "none")
        self.assertEqual(self.attempts()[0]["verification"]["status"], "none")


class VerifyEnvironmentTests(unittest.TestCase):
    def test_an_installed_package_is_not_on_a_commands_path(self):
        from continuity_plane import worker_dispatch

        other = os.pathsep.join(["/opt/a", "/opt/b"])
        installed = "/opt/env/lib/python3/site-packages"

        def command_paths(package_root, given):
            module = package_root + "/continuity_plane/"
            with mock.patch.object(worker_dispatch, "__file__", module + "worker_dispatch.py"), \
                    mock.patch.object(diagnostics, "__file__", module + "diagnostics.py"), \
                    mock.patch.dict(os.environ, {"PYTHONPATH": given}):
                with mock.patch.dict(os.environ, worker_dispatch._runner_env(), clear=True):
                    return [e().get("PYTHONPATH") for e in (dispatcher_verify._env, diagnostics._env)]

        self.assertEqual(command_paths(installed, other), [other, other])
        self.assertEqual(command_paths(installed, ""), [None, None])
        self.assertEqual(command_paths("/opt/source", ""), ["/opt/source"] * 2)

    def test_only_the_test_slot_settings_pass_through(self):
        with mock.patch.dict(os.environ, {
            "CONTINUITY_TEST_SLOTS": "3",
            "CONTINUITY_TEST_SLOT_DIR": "slots",
            "CONTINUITY_ASSIGNEE": "someone",
            "CONTINUITY_CONTROLLER_TOKEN": "secret",
        }):
            seen = {k: v for k, v in dispatcher_verify._env().items() if k.startswith("CONTINUITY_")}
        self.assertEqual(seen, {"CONTINUITY_TEST_SLOTS": "3", "CONTINUITY_TEST_SLOT_DIR": "slots"})


if __name__ == "__main__":
    unittest.main()

