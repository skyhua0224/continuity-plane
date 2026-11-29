"""Jobs record what the worker ran under, and dispatch warns or refuses on declared needs.

Auto-nice daemons demote a process by name after it starts, and every child
inherits the class, so a dispatch samples its own process before the worker
starts and the worker's /proc entries afterwards. A card declares what it
needs (task update --requires); an unmet need warns by default, refuses when
the card or the project says reject, and --ignore-runtime-requirements
overrides with a record. Sampling itself is patched in these tests so the
outcome does not depend on the host the suite runs on.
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

from continuity_plane import project_context, runtime_env, supervisor
from continuity_plane.cli import entrypoint
from continuity_plane.collaboration_registry import (
    CollaborationRegistryError,
    add_task,
    list_changes,
    register_project,
    update_task,
)
from continuity_plane.delivery_records import detail_view
from continuity_plane.worker_dispatch import (
    RUNTIME_GATE,
    configure,
    dispatch,
    list_jobs,
)


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def synthetic(**overrides):
    """A Linux sample of a normally scheduled, unprivileged process."""
    value = {
        "schema_version": runtime_env.SCHEMA,
        "sampled_at": "2026-11-29T00:00:00+00:00",
        "pid": 1,
        "platform": "linux",
        "scheduler": "normal",
        "scheduler_code": 0,
        "nice": 0,
        "ionice": "best-effort",
        "ionice_level": 4,
        "cgroup": "/user.slice/user-1000.slice/session-1.scope",
        "cap_net_admin": False,
        "cap_sys_admin": False,
        "cap_eff": "0000000000000000",
        "netns": True,
        "netns_error": None,
        "cpu_affinity": "0-3",
        "cpu_count": 4,
        "unknown": [],
    }
    value.update(overrides)
    value["unknown"] = [
        name for name in runtime_env.OBSERVED if value.get(name) is None
    ]
    return value


IDLE = dict(scheduler="idle", scheduler_code=5, nice=16, ionice="idle", ionice_level=0)
NO_NETNS = dict(netns=False, netns_error="unshare failed: Operation not permitted")
UNSAMPLED = {
    key: None
    for key in (
        "scheduler",
        "scheduler_code",
        "nice",
        "ionice",
        "ionice_level",
        "cgroup",
        "cap_net_admin",
        "cap_sys_admin",
        "cap_eff",
        "netns",
        "cpu_affinity",
        "cpu_count",
    )
}


class RuntimeEnvModuleTests(unittest.TestCase):
    def test_sample_reads_the_calling_process(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("Linux /proc fields")
        sample = runtime_env.sample()
        self.assertEqual(sample["pid"], os.getpid())
        self.assertIn(sample["scheduler"], runtime_env.SCHED_POLICIES.values())
        self.assertEqual(sample["scheduler_code"], os.sched_getscheduler(0))
        self.assertEqual(sample["nice"], os.getpriority(os.PRIO_PROCESS, 0))
        self.assertIn(sample["ionice"], runtime_env.IOPRIO_CLASSES.values())
        self.assertIsInstance(sample["cgroup"], str)
        self.assertIsInstance(sample["cap_net_admin"], bool)
        self.assertIsInstance(sample["netns"], bool)
        self.assertEqual(
            sample["cpu_count"], len(os.sched_getaffinity(0))
        )
        self.assertEqual(sample["unknown"], [])
        self.assertEqual(
            runtime_env.summary(sample).split(" ")[0],
            "sched=" + sample["scheduler"],
        )

    def test_sample_of_a_gone_process_records_unknown_instead_of_raising(self):
        sample = runtime_env.sample(999_999_999)
        for name in ("scheduler", "nice", "ionice", "cgroup", "cap_net_admin", "cpu_affinity"):
            self.assertIsNone(sample[name], name)
            self.assertIn(name, sample["unknown"])
        self.assertIn("scheduler", runtime_env.compact(sample)["unknown"])

    def test_cpu_ranges_round_trip(self):
        self.assertEqual(runtime_env._cpu_ranges({0, 1, 2, 3, 8, 10, 11}), "0-3,8,10-11")
        self.assertEqual(runtime_env._cpu_ranges({5}), "5")
        self.assertIsNone(runtime_env._cpu_ranges(set()))
        self.assertEqual(runtime_env._cpu_set("0-3,8,10-11"), {0, 1, 2, 3, 8, 10, 11})
        self.assertIsNone(runtime_env._cpu_set("garbage"))

    def test_check_reports_met_unmet_and_unknown_per_requirement(self):
        met = runtime_env.check(
            synthetic(cap_net_admin=True), list(runtime_env.REQUIREMENTS)
        )
        self.assertEqual((met["status"], met["unmet"], met["unknown"]), ("met", [], []))
        idle = runtime_env.check(synthetic(**IDLE, **NO_NETNS), ["normal-sched", "netns"])
        self.assertEqual(idle["status"], "unmet")
        self.assertEqual([row["requirement"] for row in idle["unmet"]], ["normal-sched", "netns"])
        self.assertIn("SCHED_IDLE", idle["unmet"][0]["observed"])
        self.assertIn("Operation not permitted", idle["unmet"][1]["observed"])
        self.assertTrue(all(row["causes"] and row["fixes"] for row in idle["unmet"]))
        blind = runtime_env.check(synthetic(**UNSAMPLED), ["normal-sched", "netns"])
        self.assertEqual((blind["status"], blind["unmet"], blind["unknown"]), ("unknown", [], ["normal-sched", "netns"]))
        self.assertEqual(runtime_env.check(synthetic(), [])["status"], "met")

    def test_validate_requirements_names_the_valid_values(self):
        self.assertIsNone(runtime_env.validate_requirements(None, None))
        self.assertEqual(
            runtime_env.validate_requirements(["netns", "netns", "normal-sched"], "reject"),
            {"requires": ["netns", "normal-sched"], "policy": "reject"},
        )
        with self.assertRaisesRegex(ValueError, "unknown runtime requirement 'gpu'.*normal-sched, netns, cap-net-admin"):
            runtime_env.validate_requirements(["gpu"], None)
        with self.assertRaisesRegex(ValueError, "policy 'stop' is invalid; valid policies: warn, reject"):
            runtime_env.validate_requirements(["netns"], "stop")

    def test_changed_lists_the_fields_that_moved(self):
        drift = runtime_env.changed(synthetic(), synthetic(**IDLE))
        self.assertEqual(
            [(row["field"], row["from"], row["to"]) for row in drift],
            [("scheduler", "normal", "idle"), ("nice", 0, 16), ("ionice", "best-effort", "idle")],
        )
        self.assertEqual(runtime_env.changed(None, synthetic()), [])

    def test_summary_renders_yes_no_and_unknown(self):
        text = runtime_env.summary(synthetic(**{**UNSAMPLED, "netns": True}))
        self.assertIn("sched=unknown", text)
        self.assertIn("netns=yes", text)
        self.assertIn("cap_net_admin=unknown", text)
        self.assertIn("cgroup=", runtime_env.summary(synthetic()))


class RuntimeEnvBase(unittest.TestCase):
    """A registered Git project, a linked worktree for the card and a recorder adapter."""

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
        code = (
            "import json;open("
            f"{str(self.runs)!r}"
            ",'a').write('run\\n');"
            "print(json.dumps({'type':'thread.started','thread_id':'owned-thread'}));"
            "print(json.dumps({'type':'result','result':'# Report\\nAll done.'}));"
        )
        argv = [sys.executable, "-c", code, "{prompt}"]
        configure(
            self.data,
            model="recorder",
            provider="custom",
            argv=argv,
            resume_argv=[*argv, "{thread_id}"],
        )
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

    def requires(self, *names, policy=None):
        return update_task(
            self.data,
            project_id="sample",
            task_id="task",
            requires=list(names) or None,
            requires_policy=policy,
        )

    def dispatch(self, **options):
        options.setdefault("model", "recorder")
        return dispatch(
            self.root, data_root=self.data, project_id="sample", task_id="task", **options
        )

    def events(self, name):
        return [
            row
            for row in list_changes(self.data, project_id="sample", max_results=500)[
                "changes"
            ]
            if row.get("event") == name
        ]

    def job(self, result):
        return json.loads(
            (
                self.data / "projects" / "sample" / "worker-jobs" / result["job_id"] / "job.json"
            ).read_text(encoding="utf-8")
        )

    def entry(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = entrypoint(list(argv))
        return code, out.getvalue().strip(), err.getvalue().strip()

    @staticmethod
    def sampler(*samples):
        """A sampler whose successive answers are fixed; the last one repeats."""
        calls = []

        def sample(pid=None, **_options):
            index = min(len(calls), len(samples) - 1)
            calls.append(pid)
            return dict(samples[index])

        return mock.patch.object(runtime_env, "sample", side_effect=sample)


class CardDeclarationTests(RuntimeEnvBase):
    def test_task_update_declares_replaces_and_clears_requirements(self):
        code, out, err = self.entry(
            "collaboration", "task", "update", "--data-root", str(self.data),
            "--project-id", "sample", "--task-id", "task",
            "--requires", "normal-sched", "--requires", "netns",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            detail_view(self.data, "sample", "task")["runtime_requirements"],
            {"requires": ["normal-sched", "netns"], "policy": None},
        )
        self.requires("netns", policy="reject")
        self.assertEqual(
            detail_view(self.data, "sample", "task")["runtime_requirements"],
            {"requires": ["netns"], "policy": "reject"},
        )
        shown = self.entry(
            "collaboration", "task", "show", "--data-root", str(self.data),
            "--project-id", "sample", "--task-id", "task",
        )
        self.assertEqual(
            json.loads(shown[1])["details"]["runtime_requirements"]["policy"], "reject"
        )
        update_task(
            self.data, project_id="sample", task_id="task", clear_requires=True
        )
        self.assertNotIn("runtime_requirements", detail_view(self.data, "sample", "task"))

    def test_unknown_requirement_is_refused_with_the_valid_names(self):
        err = io.StringIO()
        with self.assertRaises(SystemExit) as caught:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                entrypoint([
                    "collaboration", "task", "update", "--data-root", str(self.data),
                    "--project-id", "sample", "--task-id", "task", "--requires", "gpu",
                ])
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("normal-sched", err.getvalue())
        with self.assertRaisesRegex(ValueError, "unknown runtime requirement 'gpu'"):
            self.requires("gpu")

    def test_task_add_accepts_requirements(self):
        add_task(
            self.data, project_id="sample", task_id="other", lane_id="lane", mode="patch",
            priority="p1", title="T", objective="O", next_action="N", exit_criteria=["PASS"],
            assignee="worker", body="B", requires=["netns"], requires_policy="reject",
        )
        self.assertEqual(
            detail_view(self.data, "sample", "other")["runtime_requirements"],
            {"requires": ["netns"], "policy": "reject"},
        )


class PreflightTests(RuntimeEnvBase):
    def test_unmet_requirement_warns_before_launch_and_is_recorded_on_the_job(self):
        self.requires("normal-sched")
        err = io.StringIO()
        with self.sampler(synthetic(**IDLE)), contextlib.redirect_stderr(err):
            preview = self.dispatch(dry_run=True)
            self.assertEqual(self.events("dispatch.runtime-env-warning"), [])
            result = self.dispatch()
        self.assertEqual(preview["status"], "preview")
        self.assertEqual(preview["runtime_requirements"]["status"], "unmet")
        self.assertEqual(preview["runtime_requirements"]["action"], "warn")
        self.assertEqual(preview["launch_runtime_env"]["scheduler"], "idle")
        text = err.getvalue()
        self.assertIn("WARNING: card task declares runtime requirements this launch does not meet", text)
        self.assertIn("normal-sched: scheduler=idle (SCHED_IDLE), nice=16", text)
        self.assertIn("ananicy", text)
        self.assertIn("Observed in the launching process: sched=idle nice=16", text)
        self.assertIn("--ignore-runtime-requirements", text)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["runtime_requirements"]["action"], "warn")
        self.assertEqual(result["runtime_env"]["scheduler"], "idle")
        self.assertEqual(result["runtime_env_check"]["status"], "unmet")
        job = self.job(result)
        self.assertEqual(job["launch_runtime_env"]["nice"], 16)
        self.assertEqual(job["runtime_requirements"]["unmet"][0]["requirement"], "normal-sched")
        self.assertEqual(job["runtime_env_samples"][0]["elapsed_seconds"], 0.0)
        self.assertEqual(job["runtime_env_check"]["status"], "unmet")
        warning = self.events("dispatch.runtime-env-warning")
        self.assertEqual(len(warning), 1)
        self.assertEqual(warning[0]["unmet"], ["normal-sched"])
        self.assertEqual(warning[0]["runtime_env"]["scheduler"], "idle")
        unmet = self.events("attempt.runtime-env-unmet")
        self.assertEqual(len(unmet), 1)
        self.assertEqual(unmet[0]["reason"], "normal-sched")
        self.assertEqual(unmet[0]["job_id"], result["job_id"])
        self.assertEqual(
            self.events("attempt.started")[0]["runtime_env"]["scheduler"], "idle"
        )
        self.assertEqual(
            self.events("attempt.finished")[0]["runtime_env"]["scheduler"], "idle"
        )
        listed = list_jobs(self.data, project_id="sample")["items"][0]
        self.assertEqual(listed["runtime_env"]["scheduler"], "idle")
        self.assertEqual(listed["runtime_env_status"], "unmet")
        self.assertEqual(
            listed["runtime_requirements"],
            {"requires": ["normal-sched"], "policy": "warn", "status": "unmet", "action": "warn"},
        )
        code, out, err = self.entry(
            "worker", "report", "--data-root", str(self.data), "--project-id", "sample",
            "--task-id", "task",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("runtime_env sched=idle nice=16 ionice=idle netns=yes", out)
        self.assertIn(
            "runtime_requirements requires=normal-sched preflight=unmet/warn after_start=unmet unmet=normal-sched",
            out,
        )
        self.assertTrue(out.splitlines()[0].startswith("report_sha256="))

    def test_met_requirements_start_quietly(self):
        self.requires("normal-sched", "netns")
        err = io.StringIO()
        with self.sampler(synthetic(cap_net_admin=True)), contextlib.redirect_stderr(err):
            result = self.dispatch()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["runtime_requirements"], {
            "requires": ["normal-sched", "netns"], "policy": "warn",
            "status": "met", "action": "proceed", "unmet": [], "unknown": [],
        })
        self.assertEqual(err.getvalue(), "")
        for event in ("dispatch.runtime-env-warning", "attempt.runtime-env-unmet"):
            self.assertEqual(self.events(event), [])

    def test_card_reject_policy_refuses_and_names_the_ways_forward(self):
        self.requires("normal-sched", policy="reject")
        with self.sampler(synthetic(**IDLE)):
            with self.assertRaises(CollaborationRegistryError) as caught:
                self.dispatch(dry_run=True)
            self.assertEqual(caught.exception.details["failed_gate"], RUNTIME_GATE)
            self.assertEqual(self.events("dispatch.runtime-env-refused"), [])
            with self.assertRaises(CollaborationRegistryError) as caught:
                self.dispatch()
        error = caught.exception
        message = str(error)
        self.assertIn("requirement policy is reject; no worker started", message)
        self.assertIn("normal-sched: scheduler=idle", message)
        self.assertIn("Fix the launch as above, or relax the gate", message)
        self.assertIn("--requires-policy warn", error.details["task_update_command"])
        self.assertIn("--ignore-runtime-requirements", error.details["dispatch_command"])
        self.assertEqual(error.details["unmet"], ["normal-sched"])
        self.assertEqual(error.details["policy"], "reject")
        self.assertEqual(self.runs.exists(), False)
        refused = self.events("dispatch.runtime-env-refused")
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0]["gate"], RUNTIME_GATE)

    def test_project_policy_rejects_unless_the_card_says_otherwise(self):
        self.requires("netns")
        project_context.context_set(
            self.data, "sample", self.root, "refs/heads/main",
            worker_requirements_policy="reject", controller="controller",
        )
        self.assertEqual(
            project_context.worker_requirements_guard(self.data, "sample")["policy"],
            "reject",
        )
        code, out, err = self.entry(
            "collaboration", "context-show", "--data-root", str(self.data),
            "--project-id", "sample", "--root", str(self.root),
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out)["worker_requirements_guard"]["policy"], "reject"
        )
        with self.sampler(synthetic(**NO_NETNS)):
            with self.assertRaises(CollaborationRegistryError) as caught:
                self.dispatch()
            self.requires("netns", policy="warn")
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                result = self.dispatch()
        self.assertIn("netns: cannot create a network namespace", str(caught.exception))
        self.assertEqual(result["runtime_requirements"]["action"], "warn")
        self.assertIn("unprivileged user namespaces", err.getvalue())
        with self.assertRaisesRegex(ValueError, "worker-requirements-policy must be warn or reject"):
            project_context.context_set(
                self.data, "sample", self.root, "refs/heads/main",
                worker_requirements_policy="stop", controller="controller",
            )

    def test_default_project_policy_is_warn(self):
        self.assertEqual(
            project_context.worker_requirements_guard(self.data, "sample"),
            {
                "policy": "warn",
                "mechanism": project_context._WORKER_REQUIREMENTS_MECHANISM,
                "recorded_at": None,
            },
        )
        code, out, err = self.entry(
            "collaboration", "context-show", "--data-root", str(self.data),
            "--project-id", "sample", "--root", str(self.root),
        )
        self.assertEqual(json.loads(out)["worker_requirements_guard"]["policy"], "warn")

    def test_ignore_flag_overrides_reject_and_records_the_override(self):
        self.requires("normal-sched", policy="reject")
        # Stub the sample: the test host may itself run at either scheduler class.
        with self.sampler(synthetic(**IDLE)):
            code, out, err = self.entry(
                "dispatch", "--data-root", str(self.data), "--project-id", "sample",
                "--task-id", "task", "--model", "recorder", "--dry-run",
                "--ignore-runtime-requirements",
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["runtime_requirements"]["action"], "ignored")
        err = io.StringIO()
        with self.sampler(synthetic(**IDLE)), contextlib.redirect_stderr(err):
            result = self.dispatch(ignore_runtime_requirements=True)
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["runtime_requirements"]["action"], "ignored")
        self.assertIn("--ignore-runtime-requirements was given", err.getvalue())
        self.assertEqual(self.events("dispatch.runtime-env-refused"), [])
        self.assertEqual(len(self.events("dispatch.runtime-env-override")), 1)

    def test_requirements_that_cannot_be_verified_are_noted_not_refused(self):
        self.requires("netns", policy="reject")
        err = io.StringIO()
        with self.sampler(synthetic(netns=None, netns_error="unshare not found")), contextlib.redirect_stderr(err):
            result = self.dispatch()
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual(result["runtime_requirements"]["status"], "unknown")
        self.assertEqual(result["runtime_requirements"]["action"], "proceed")
        self.assertIn("NOTE: card task declares netns, which cannot be verified", err.getvalue())
        self.assertNotIn("WARNING", err.getvalue())


class PostStartSamplingTests(RuntimeEnvBase):
    """A demotion that happens after the worker started is found by the resamples."""

    def attempt(self, requires, samples, *, seconds=0.05):
        seen = []
        answers = iter(samples)

        def sample(pid=None, *, probe_netns=True):
            value = next(answers, samples[-1])
            seen.append((pid, value["scheduler"], probe_netns))
            return dict(value)

        with mock.patch.object(runtime_env, "sample", side_effect=sample):
            result = supervisor.run_attempt(
                self.data,
                project_id="sample",
                task_id="task",
                assignee="worker",
                command=[sys.executable, "-c", "import time; time.sleep(0.4)"],
                model="recorder",
                timeout_seconds=30,
                idle_timeout_seconds=30,
                heartbeat_seconds=0.1,
                runtime_requires=requires,
                runtime_sample_seconds=seconds,
            )
        return result, seen

    def test_a_late_demotion_journals_unmet_once_and_keeps_the_changes(self):
        result, seen = self.attempt(
            ("normal-sched",),
            [synthetic(), synthetic(), synthetic(**IDLE)],
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertGreaterEqual(len(seen), 3)
        # Only the first sample and the one where the scheduler changed are kept.
        kept = result["runtime_env_samples"]
        self.assertEqual([row["scheduler"] for row in kept], ["normal", "idle"])
        # The namespace probe starts a process, so it runs on the first sample only.
        self.assertEqual([probe for _, _, probe in seen], [True] + [False] * (len(seen) - 1))
        self.assertTrue(seen[0][0])  # sampled by the worker's pid, not the supervisor's
        self.assertNotEqual(seen[0][0], os.getpid())
        self.assertEqual(result["runtime_env_check"]["status"], "unmet")
        self.assertEqual(result["runtime_env"]["scheduler"], "idle")
        unmet = self.events("attempt.runtime-env-unmet")
        self.assertEqual(len(unmet), 1)
        self.assertEqual(unmet[0]["reason"], "normal-sched")
        self.assertEqual(unmet[0]["requires"], ["normal-sched"])
        changed = self.events("attempt.runtime-env-changed")
        self.assertEqual(len(changed), 1)
        self.assertEqual(
            [row["field"] for row in changed[0]["drift"]], ["scheduler", "nice", "ionice"]
        )
        finished = self.events("attempt.finished")[0]
        self.assertEqual(finished["runtime_env"]["scheduler"], "idle")
        self.assertEqual(finished["runtime_env_check"]["status"], "unmet")
        self.assertEqual(self.events("job.completed")[0]["runtime_env"]["scheduler"], "idle")

    def test_demoted_at_start_is_journaled_at_once_and_not_repeated(self):
        result, _ = self.attempt(("normal-sched", "netns"), [synthetic(**IDLE)])
        self.assertEqual(result["runtime_env_check"]["status"], "unmet")
        self.assertEqual(len(self.events("attempt.runtime-env-unmet")), 1)
        self.assertEqual(self.events("attempt.runtime-env-changed"), [])
        self.assertEqual(
            self.events("attempt.started")[0]["runtime_env"]["scheduler"], "idle"
        )

    def test_without_requirements_drift_is_journaled_but_not_a_warning(self):
        result, _ = self.attempt((), [synthetic(), synthetic(**IDLE)])
        self.assertEqual(result["runtime_env_check"]["status"], "met")
        self.assertEqual(self.events("attempt.runtime-env-unmet"), [])
        self.assertEqual(len(self.events("attempt.runtime-env-changed")), 1)

    def test_sampling_failure_never_fails_the_worker(self):
        with mock.patch.object(
            runtime_env, "sample", side_effect=OSError("proc unavailable")
        ):
            result = supervisor.run_attempt(
                self.data,
                project_id="sample",
                task_id="task",
                assignee="worker",
                command=[sys.executable, "-c", "print('ok')"],
                timeout_seconds=30,
                idle_timeout_seconds=30,
                runtime_requires=("normal-sched",),
            )
        self.assertEqual(result["status"], "completed", result)
        self.assertIn("runtime environment sampling failed", result["runtime_sampling_error"])
        self.assertNotIn("runtime_env", result)

    def test_unknown_requirement_names_are_refused(self):
        with self.assertRaisesRegex(ValueError, "runtime_requires must name known requirements"):
            supervisor.run_attempt(
                self.data, project_id="sample", task_id="task", assignee="worker",
                command=["true"], runtime_requires=("gpu",),
            )


if __name__ == "__main__":
    unittest.main()
