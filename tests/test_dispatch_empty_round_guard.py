"""A resume is refused after two ended attempts that produced nothing new.

Every dispatched job records what the worktree and the card showed when it
started. A resume judges the last two ended attempts by the distance from
their own start to the start of the next attempt (or to the present): an
attempt is empty when the HEAD gained no commits, the card gained no
verification record and the report named no number or evidence file it had
not named before. Two empty attempts in a row refuse the next resume with
failed_gate=empty_rounds; `--force --force-reason` resumes anyway and records
the reason; a handoff to another model is the other way forward.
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
from pathlib import Path
from unittest import mock

from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import (
    CollaborationRegistryError,
    add_task,
    list_changes,
    register_project,
    update_task,
)
from continuity_plane.worker_dispatch import (
    _report_evidence,
    configure,
    dispatch,
    model_handoff,
)


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


class EmptyRoundGuardBase(unittest.TestCase):
    """A registered Git project, a linked worktree for the card and a recorder adapter.

    The adapter prints a thread id, so the card can be resumed, and appends a
    line to a runs file, so a test can tell whether an attempt started.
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
        self.adapter("second")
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
            worktree=self.worktree,
            body="Implement the bounded parser",
        )

    def adapter(self, model):
        code = (
            "import json;open("
            f"{str(self.runs)!r}"
            ",'a').write('run\\n');"
            "print(json.dumps({'type':'thread.started','thread_id':'owned-thread'}));"
            "print('done')"
        )
        argv = [sys.executable, "-c", code, "{prompt}"]
        configure(
            self.data,
            model=model,
            provider="custom",
            argv=argv,
            resume_argv=[*argv, "{thread_id}"],
        )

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

    def commit(self, name="work"):
        """Progress a worker could have committed in the card worktree."""
        (self.worktree / f"{name}.txt").write_text(name + "\n")
        git(self.worktree, "add", "-A")
        git(self.worktree, "commit", "-qm", name)

    def report(self, text):
        """Attach a report to the card as report_final does."""
        update_task(self.data, project_id="sample", task_id="task", report={"text": text})

    def verify(self):
        """Record structured verification for the current HEAD as report_final does."""
        head = git(self.worktree, "rev-parse", "HEAD")
        update_task(
            self.data,
            project_id="sample",
            task_id="task",
            commit=head,
            verification_data={
                "commit": head,
                "actor": "worker",
                "checks": [
                    {
                        "name": "tests",
                        "command": "python -m unittest",
                        "status": "pass",
                        "result": "3 tests pass",
                        "required": True,
                    }
                ],
                "unverified": [],
            },
        )

    def refused(self, **options):
        with self.assertRaises(CollaborationRegistryError) as caught:
            self.dispatch(**options)
        return caught.exception

    def attempts(self):
        directory = self.data / "projects" / "sample" / "worker-jobs"
        return sorted(
            (json.loads(path.read_text()) for path in directory.glob("job-*/job.json")),
            key=lambda job: job["dispatched_at"],
        )

    def events(self, name):
        return [
            row
            for row in list_changes(self.data, project_id="sample", max_results=500)[
                "changes"
            ]
            if row.get("event") == name
        ]

    def entry(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entrypoint(list(argv))
        return code, out.getvalue().strip(), err.getvalue().strip()


class EmptyRoundGuardTests(EmptyRoundGuardBase):
    def test_two_empty_rounds_refuse_the_next_resume(self):
        self.round()
        self.round()
        error = self.refused(resume=True)
        self.assertEqual(error.details["failed_gate"], "empty_rounds")
        self.assertEqual(error.details["reason"], "two-empty-rounds")
        self.assertEqual(len(error.details["rounds"]), 2)
        for row in error.details["rounds"]:
            self.assertTrue(row["judged"])
            self.assertTrue(row["empty"])
            self.assertEqual(row["commits"], 0)
            self.assertEqual(row["new_verification_records"], 0)
            self.assertEqual(row["new_report_numbers"], 0)
            self.assertEqual(row["new_evidence_files"], 0)
        message = str(error)
        self.assertIn("empty-round guard", message)
        self.assertIn("worktree HEAD gained no commits", message)
        self.assertIn("verification record", message)
        self.assertIn("evidence file", message)
        self.assertIn("worker handoff --project-id sample --task-id task --to-model MODEL", message)
        self.assertIn("worker resume --project-id sample --task-id task --force --force-reason", message)
        self.assertIn("(configured: recorder, second)", message)
        self.assertIn("no worker started", message)
        self.assertEqual(error.details["threshold"], 2)
        self.assertEqual(self.runs.read_text().splitlines(), ["run", "run"])

    def test_attempts_stopped_by_the_provider_are_not_rounds(self):
        self.round()
        self.round()
        history = self.data / "projects" / "sample" / "worker-job-history.json"
        rows = json.loads(history.read_text())
        for row in rows.values():
            row.update(status="failed", failure_class="rate-limit")
        history.write_text(json.dumps(rows))
        self.round()  # neither earlier attempt counts, so this resume is allowed
        self.assertEqual(len(self.runs.read_text().splitlines()), 3)

    def test_a_commit_in_the_latest_round_allows_the_resume(self):
        self.round()
        self.round()
        self.commit()
        self.round()
        self.assertEqual(len(self.runs.read_text().splitlines()), 3)

    def test_a_commit_in_the_earlier_round_allows_the_resume(self):
        self.round()
        self.commit()
        self.round()
        self.round()
        self.assertEqual(len(self.runs.read_text().splitlines()), 3)

    def test_one_empty_round_after_a_productive_one_is_allowed(self):
        self.round()
        self.commit()
        self.round()
        self.round()
        # The third and fourth attempts were both empty, so a fifth is refused.
        error = self.refused(resume=True)
        self.assertEqual(error.details["failed_gate"], "empty_rounds")
        self.assertEqual(
            [row["empty"] for row in error.details["rounds"]], [True, True]
        )

    def test_new_report_numbers_allow_the_resume(self):
        self.report("Ran the suite: 10 passed, 2 failed.")
        self.round()
        self.round()
        self.report("Ran the suite: 12 passed, 0 failed.")
        self.round()
        self.assertEqual(len(self.runs.read_text().splitlines()), 3)

    def test_a_report_with_the_same_numbers_is_still_empty(self):
        self.report("HEAD 1a2b3c4 at 2026-11-28T10:00:00+08:00: 10 passed, 2 failed.")
        self.round()
        self.report("HEAD 9f8e7d6 at 2026-11-29T11:30:00+08:00: 10 passed, 2 failed.")
        self.round()
        self.report("HEAD 4d5c6b7 at 2026-11-30T09:15:00+08:00: 10 passed, 2 failed.")
        error = self.refused(resume=True)
        self.assertEqual(error.details["failed_gate"], "empty_rounds")
        self.assertEqual(error.details["rounds"][-1]["new_report_numbers"], 0)
        self.assertEqual(error.details["rounds"][-1]["end_head"], error.details["rounds"][-1]["start_head"])

    def test_a_new_evidence_file_reference_allows_the_resume(self):
        self.report("Results in results/summary.md.")
        self.round()
        self.round()
        self.report("Results in results/summary.md and results/timeline.csv.")
        self.round()
        self.assertEqual(len(self.runs.read_text().splitlines()), 3)

    def test_a_new_verification_record_allows_the_resume(self):
        self.round()
        self.round()
        self.verify()
        self.round()
        self.assertEqual(len(self.runs.read_text().splitlines()), 3)

    def test_uncommitted_changes_do_not_count_as_progress(self):
        self.round()
        self.round()
        (self.worktree / "wip.txt").write_text("unfinished\n")
        error = self.refused(resume=True)
        self.assertEqual(error.details["failed_gate"], "empty_rounds")

    def test_a_single_ended_attempt_is_not_judged(self):
        self.round()
        result = self.dispatch(resume=True, dry_run=True)
        self.assertEqual(result["status"], "preview")
        self.assertEqual(len(result["round_check"]["rounds"]), 1)
        self.assertEqual(result["round_check"]["rounds"][0]["empty"], True)
        self.assertNotIn("forced", result["round_check"])

    def test_every_job_records_its_start_snapshot(self):
        self.round()
        self.commit()
        self.round()
        first, second = self.attempts()
        base = git(self.root, "rev-parse", "main")
        self.assertEqual(first["round_start"]["head"], base)
        self.assertEqual(second["round_start"]["head"], git(self.worktree, "rev-parse", "HEAD"))
        self.assertEqual(first["round_start"]["verification_records"], 0)
        self.assertEqual(second["round_check"]["rounds"][0]["commits"], 1)

    def test_attempts_without_a_start_snapshot_are_not_judged(self):
        self.round()
        self.round()
        for job in self.attempts():
            path = Path(job["job_dir"]) / "job.json"
            document = json.loads(path.read_text())
            document.pop("round_start")
            path.write_text(json.dumps(document))
        result = self.dispatch(resume=True, dry_run=True)
        self.assertEqual(result["status"], "preview")
        self.assertEqual([row["judged"] for row in result["round_check"]["rounds"]], [False, False])

    def test_an_attempt_still_in_flight_is_not_judged(self):
        self.round()
        second = self.round()
        history = self.data / "projects" / "sample" / "worker-job-history.json"
        rows = json.loads(history.read_text())
        rows[second["job_id"]]["status"] = "running"
        history.write_text(json.dumps(rows))
        result = self.dispatch(resume=True, dry_run=True)
        self.assertEqual(result["status"], "preview")
        self.assertEqual(len(result["round_check"]["rounds"]), 1)

    def test_preview_reports_the_refusal_without_an_event(self):
        self.round()
        self.round()
        error = self.refused(resume=True, dry_run=True)
        self.assertEqual(error.details["failed_gate"], "empty_rounds")
        self.assertEqual(self.events("dispatch.resume-refused"), [])

    def test_refusal_is_recorded_in_the_change_feed(self):
        self.round()
        second = self.round()
        self.refused(resume=True)
        events = self.events("dispatch.resume-refused")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["gate"], "empty_rounds")
        self.assertEqual(events[0]["previous_job"], second["job_id"])
        self.assertEqual(len(events[0]["rounds"]), 2)

    def test_force_without_a_reason_is_refused(self):
        self.round()
        self.round()
        error = self.refused(resume=True, force=True)
        self.assertEqual(error.details["failed_gate"], "empty_rounds")
        self.assertEqual(error.details["reason"], "force-reason-missing")
        error = self.refused(resume=True, force=True, force_reason="   ")
        self.assertEqual(error.details["reason"], "force-reason-missing")

    def test_force_with_a_reason_resumes_and_records_the_reason(self):
        self.round()
        self.round()
        result = self.round(force=True, force_reason="approach changed: run the suite first")
        self.assertTrue(result["round_check"]["forced"])
        self.assertEqual(
            result["round_check"]["force_reason"], "approach changed: run the suite first"
        )
        forced = self.events("dispatch.resume-forced")
        self.assertEqual(len(forced), 1)
        self.assertEqual(forced[0]["force_reason"], "approach changed: run the suite first")
        self.assertEqual(len(forced[0]["rounds"]), 2)
        self.assertEqual(self.events("dispatch.resume-refused"), [])
        self.assertEqual(len(self.runs.read_text().splitlines()), 3)

    def test_a_forced_preview_records_no_event(self):
        self.round()
        self.round()
        result = self.dispatch(resume=True, dry_run=True, force=True, force_reason="preview")
        self.assertTrue(result["round_check"]["forced"])
        self.assertEqual(self.events("dispatch.resume-forced"), [])

    def test_force_on_a_fresh_dispatch_is_refused(self):
        with self.assertRaisesRegex(ValueError, "--force applies to worker resume only"):
            self.dispatch(force=True, force_reason="not applicable")
        self.assertFalse(self.runs.exists())

    def test_the_next_resume_needs_its_own_force(self):
        self.round()
        self.round()
        self.round(force=True, force_reason="try once more")
        error = self.refused(resume=True)
        self.assertEqual(error.details["failed_gate"], "empty_rounds")


class EmptyRoundHandoffTests(EmptyRoundGuardBase):
    def test_handoff_to_another_model_is_not_blocked(self):
        self.round()
        self.round()
        result = model_handoff(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="task",
            to_model="second",
            controller="controller",
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["handoff_to"], "second")
        self.assertEqual(len(self.runs.read_text().splitlines()), 3)


class EmptyRoundCliTests(EmptyRoundGuardBase):
    def common(self, *argv):
        return ("--data-root", str(self.data), "--project-id", "sample", *argv)

    def test_worker_resume_reports_the_gate_as_json(self):
        self.round()
        self.round()
        code, out, err = self.entry("worker", "resume", *self.common("--task-id", "task"))
        self.assertEqual(code, 2)
        error = json.loads(err)
        self.assertEqual(error["status"], "error")
        self.assertEqual(error["failed_gate"], "empty_rounds")
        self.assertEqual(error["reason"], "two-empty-rounds")
        self.assertEqual(len(error["rounds"]), 2)
        self.assertIn("--to-model MODEL", error["handoff_command"])
        self.assertEqual(error["configured_models"], ["recorder", "second"])
        self.assertEqual(self.runs.read_text().splitlines(), ["run", "run"])

    def test_worker_resume_force_passes_with_a_reason(self):
        self.round()
        self.round()
        code, out, err = self.entry(
            "worker",
            "resume",
            *self.common(
                "--task-id", "task", "--force", "--force-reason", "controller reviewed"
            ),
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["round_check"]["forced"])
        self.assertEqual(len(self.runs.read_text().splitlines()), 3)

    def test_worker_resume_force_without_a_reason_is_an_error(self):
        self.round()
        self.round()
        code, out, err = self.entry(
            "worker", "resume", *self.common("--task-id", "task", "--force")
        )
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(err)["reason"], "force-reason-missing")

    def test_top_level_resume_task_reports_the_gate_and_accepts_force(self):
        self.round()
        self.round()
        code, out, err = self.entry("resume", "task", *self.common("--dry-run"))
        self.assertEqual(code, 2, err)
        self.assertEqual(json.loads(err)["failed_gate"], "empty_rounds")
        code, out, err = self.entry(
            "resume",
            "task",
            *self.common("--force", "--force-reason", "reviewed by controller"),
        )
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["round_check"]["forced"])

    def test_queue_launch_of_a_blocked_card_is_blocked_with_the_gate(self):
        from continuity_plane import dispatch_queue

        self.round()
        self.round()
        dispatch_queue.enqueue(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="task",
            model="recorder",
            request_id="queued",
        )
        result = dispatch_queue.run(
            self.root, data_root=self.data, project_id="sample", max_launches=1
        )
        self.assertEqual(len(result["blocked"]), 1, result)
        self.assertIn("empty-round guard", result["blocked"][0]["reason"])
        self.assertEqual(self.runs.read_text().splitlines(), ["run", "run"])


class ReportEvidenceTests(unittest.TestCase):
    def test_numbers_and_files_ignore_hashes_dates_and_stamps(self):
        numbers, files = _report_evidence(
            "HEAD 1a2b3c4d at 2026-11-28T10:00:00+08:00 (stamp 20261128T100000Z): "
            "12 passed, 2 failed; 45.5% coverage; job-0f1e2d3c4b5a6978. "
            "See tests/test_x.py and results/summary.md. e.g. i.e. v1.2"
        )
        self.assertEqual(numbers, ["1.2", "12", "2", "45.5"])
        self.assertEqual(files, ["results/summary.md", "tests/test_x.py"])

    def test_empty_text_has_no_evidence(self):
        self.assertEqual(_report_evidence(""), ([], []))
        self.assertEqual(_report_evidence(None), ([], []))


if __name__ == "__main__":
    unittest.main()
