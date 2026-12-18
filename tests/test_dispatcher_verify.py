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
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from continuity_plane import dispatcher_verify, verification_gate as vg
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
        self.assertEqual(record["job_id"], "job-other")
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

    def test_a_review_or_failed_job_that_changed_nothing_runs_no_commands(self):
        ran = self.tmp / "ran.txt"
        command = f"{sys.executable} -c \"open({str(ran)!r}, 'a').write('x')\""
        self.policy(("unit", command))
        self.round()
        # A run under another time limit is not reused, so only the skip counts.
        self.policy(("unit", command, 30))
        before = ran.read_text()
        tip = git(self.worktree, "rev-parse", "HEAD")
        idle = {"task_mode": "review", "round_start": {"head": tip}}
        out, _ = self.verified(**idle)
        self.assertEqual((out["status"], out["commands"]), ("skipped", 1))
        self.assertIn("the review changed nothing at " + tip[:12], out["reason"])
        out, _ = self.verified(status="failed", **{**idle, "task_mode": "patch"})
        self.assertIn("the failed job changed nothing", out["reason"])
        self.assertEqual(ran.read_text(), before)
        for case in (
            {"task_mode": "patch"},
            {"round_start": {"head": "0" * 40}},
            {"round_start": None},
            {"verify": [{"name": "unit", "command": command, "required": True}]},
        ):
            with self.subTest(case=case):
                # The first of them leaves a record the next could reuse.
                self.policy(("unit", command, 31 + ran.read_text().count("x")))
                out, _ = self.verified(**{**idle, **case})
                self.assertEqual(out["status"], "pass")
        self.assertEqual(ran.read_text(), before + "xxxx")

    def test_a_card_that_names_a_commit(self):
        # continuity_report_final writes HEAD on the card before the job ends.
        self.policy(("unit", f"{sys.executable} -c pass"))
        self.round()
        tip = git(self.worktree, "rev-parse", "HEAD")
        idle = {"round_start": {"head": tip}}
        self.verified(task_mode="review", **idle)
        update_task(self.data, project_id="sample", task_id="other", commit=tip)
        ledger = _load_ledger(self.data, "sample")
        card = next(t for t in ledger["tasks"] if t["task_id"] == "other")
        details = ledger["task_details"]["other"]
        # A review read that commit: no run, and none is asked for.
        self.assertEqual(self.verified(task_mode="review", **idle)[0]["status"], "skipped")
        self.assertEqual(vg.completion_gaps(card, details), [])
        self.assertEqual(len(vg.completion_gaps({**card, "mode": "patch"}, details)), 1)
        # A failed round of other work may still owe a run for that commit.
        out, _ = self.verified(status="failed", task_mode="patch", **idle)
        self.assertEqual(out["status"], "pass")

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


class VerifyFlagTests(DispatcherVerifyBase):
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


if __name__ == "__main__":
    unittest.main()

