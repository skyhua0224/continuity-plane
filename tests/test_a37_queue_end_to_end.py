"""The queue really starts workers, and retries keep the work already done."""

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from tests import allow_any_checkout
from continuity_plane import dispatch_queue as queue
from continuity_plane.collaboration_registry import (
    add_task,
    project_data_dir,
    register_project,
)
from continuity_plane.controller_lease import PROJECT_TOKEN_FILE, acquire, reservation_report, resolve_token
from continuity_plane.controller_token import NOTICE, TOKEN_ENV, read_token_file
from continuity_plane.remote_cli import forward
from continuity_plane.worker_dispatch import configure, dispatch

SESSION = (
    "import json;"
    "print(json.dumps({'type':'thread.started','thread_id':'thread-1'}));"
    "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'done'}}))"
)


class ControllerTokenTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name) / "data"
        self.root = Path(temp.name) / "repo"
        self.root.mkdir()
        register_project(self.data, project_id="sample", control_root=self.root)
        self.token = uuid.uuid4().hex
        self.file = self.root / "lease"
        self.file.touch(mode=0o600)
        self.file.write_text(self.token + "\n")
        acquire(self.data, "sample", owner="lead", token=self.token)
        self.renew = ["controller", "renew", "--owner", "lead"]

    def cli(self, *words, env_token="", success=True):
        result = subprocess.run(
            [sys.executable, "-m", "continuity_plane.cli", *words,
             "--project-id", "sample", "--data-root", str(self.data)],
            env={**os.environ, TOKEN_ENV: env_token}, capture_output=True, text=True, timeout=10,
        )
        self.assertFalse(self.token in result.stdout + result.stderr)
        self.assertEqual(result.returncode, 0 if success else 2)
        return result

    def test_explicit_credentials_override_stale_environment(self):
        other = uuid.uuid4().hex
        for options, env in [(["--token", self.token], other), ([], self.token),
                             (["--controller-token-file", self.file, "--token", other], other)]:
            result = self.cli(*self.renew, *options, env_token=env)
            self.assertTrue(other not in result.stderr + result.stdout)
            self.assertEqual(json.loads(result.stdout)["owner"], "lead")

    def test_acquire_does_not_reuse_environment(self):
        self.cli("controller", "release", "--owner", "lead", env_token=self.token)
        result = self.cli("controller", "acquire", "--owner", "lead", env_token=self.token)
        self.assertTrue(json.loads(result.stdout)["token"] != self.token)

    def test_legacy_warning_only_on_terminal(self):
        from continuity_plane.cli import main

        with patch.object(sys, "stderr", io.StringIO()) as errors, patch.object(sys, "stdout", io.StringIO()):
            with patch.object(errors, "isatty", return_value=True):
                main([*self.renew, "--token", self.token, "--project-id", "sample", "--data-root", str(self.data)])
            self.assertTrue(errors.getvalue() == NOTICE + "\n")
        result = self.cli("worker", "queue", "run", "--controller-token", self.token, "--format", "json")
        self.assertTrue(result.stderr == "")
        self.assertIsInstance(json.loads(result.stdout), dict)
        failed = self.cli(*self.renew, "--token", uuid.uuid4().hex, success=False)
        self.assertEqual(json.loads(failed.stderr)["status"], "error")

    def test_server_project_file_follows_symlinks_and_allows_empty(self):
        path = project_data_dir(self.data, "sample") / PROJECT_TOKEN_FILE
        path.symlink_to(self.file)
        self.assertTrue(resolve_token(self.data, "sample") == self.token)
        self.file.write_text("")
        self.assertIsNone(resolve_token(self.data, "sample"))

    def test_ambiguous_option_error_masks_value(self):
        self.cli("worker", "queue", "run", "--controller-tok=" + self.token, success=False)

    def test_restart_ignores_modules_in_the_working_directory(self):
        hostile = self.root / "hostile"
        (hostile / "continuity_plane").mkdir(parents=True)
        for name in ("json.py", "continuity_plane/__init__.py"):
            (hostile / name).write_text("raise SystemExit('imported from the working directory')")
        code = ("import sys; from continuity_plane.controller_token import _restart_queue; "
                "sys.argv = ['continuity', '--version', '--controller-token', 'x']; _restart_queue('x')")
        root = Path(__file__).resolve().parent.parent
        result = subprocess.run([sys.executable, "-P", "-c", code], cwd=hostile, capture_output=True, text=True,
                                env={**os.environ, "PYTHONPATH": str(root)}, check=False)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertTrue(result.stdout.strip())

    def test_resident_restart_guard(self):
        with patch.dict(os.environ, {"CONTINUITY_QUEUE_REEXEC": "1"}):
            result = self.cli("worker", "queue", "run", "--watch", "--controller-token", self.token, success=False)
        self.assertEqual(json.loads(result.stderr)["message"], NOTICE)

    def test_old_state_host_refusal_explains_upgrade_order(self):
        def old_host(command, **options):
            receipt = {"return_code": 2, "stdout": "", "stderr": "a project-scoped token is required"}
            return subprocess.CompletedProcess(command, 0, json.dumps(receipt), "")

        result = forward(["controller", "wake-target", "clear"], host="state", root=str(self.root),
                         controller_token=self.token, runner=old_host)
        self.assertIn("upgrade the state host first", result["stderr"])

    @unittest.skipUnless(hasattr(os, "getuid"), "requires POSIX ownership")
    def test_wrong_owner_is_rejected(self):
        with patch.object(os, "getuid", return_value=os.getuid() + 1):
            with self.assertRaisesRegex(ValueError, "owner"):
                read_token_file(self.file)

    def test_invalid_files_never_fall_back_to_environment(self):
        link = self.root / "link"
        link.symlink_to(self.file)
        for path in (link, self.root, "", self.root / "missing"):
            self.cli(*self.renew, "--controller-token-file", path, env_token=self.token, success=False)
        self.file.chmod(0o640)
        self.cli(*self.renew, "--controller-token-file", self.file, env_token=self.token, success=False)
        self.file.chmod(0o600)
        self.file.write_text("\n")
        self.cli(*self.renew, "--controller-token-file", self.file, env_token=self.token, success=False)

    def test_remote_target_uses_stdin_only(self):
        def transport(command, **options):
            request = json.loads(options["input"])
            self.assertTrue(request.pop("controller_token") == self.token)
            self.assertFalse(self.token in json.dumps([command, request]))
            return subprocess.run(
                [sys.executable, "-c", "from continuity_plane.remote_cli import receive_main; receive_main()"],
                env={**os.environ, "CONTINUITY_DATA_ROOT": str(self.data)}, **options,
            )

        result = forward(
            ["controller", "wake-target", "set", "--project-id", "sample", "--owner", "lead",
             "--type", "t3-thread", "--thread", "mcp:session-2", "--token=" + self.token],
            host="state", root=str(self.root), controller_token=self.token, runner=transport,
        )
        self.assertFalse(self.token in json.dumps(result))
        self.assertEqual(result["return_code"], 0)


class QueueEndToEndTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.data = self.tmp / "data"
        self.root = self.tmp / "repo"
        self.root.mkdir()
        register_project(self.data, project_id="sample", control_root=self.root)
        allow_any_checkout(self.data, "sample")
        add_task(
            self.data,
            project_id="sample",
            task_id="task",
            lane_id="main",
            mode="patch",
            priority="p1",
            title="Queued card",
            objective="Run from the queue",
            next_action="Start",
            exit_criteria=["Done"],
            assignee="worker-fake",
            worktree=self.root,
            body="Do the work",
        )
        self.marker = self.tmp / "ran.txt"
        program = (
            f"import pathlib,sys;pathlib.Path({str(self.marker)!r}).write_text(sys.argv[-1]);{SESSION}"
        )
        configure(
            self.data,
            model="fake",
            provider="custom",
            argv=[sys.executable, "-c", program, "{prompt}"],
            resume_argv=[sys.executable, "-c", program, "{thread_id}", "{prompt}"],
        )

    def jobs(self):
        return json.loads(
            (project_data_dir(self.data, "sample") / "worker-jobs.json").read_text()
        )

    def wait_for_job(self):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            job = self.jobs().get("task", {})
            # The status turns terminal while the supervisor is still finishing;
            # the card takes no new job until its reservation is released.
            if job.get("status") not in (None, "dispatched", "running") and not (
                reservation_report(self.data, "sample")["items"]
            ):
                return job
            time.sleep(0.1)
        self.fail("the queued worker did not finish")

    def run_queue(self):
        return queue.run(
            self.root,
            data_root=self.data,
            project_id="sample",
            max_launches=1,
        )

    @unittest.skipUnless(Path("/proc/self/cmdline").exists(), "requires Linux procfs")
    def test_resident_queue_supervisor_and_worker_argv(self):
        self.check_resident_queue(joined=False)

    @unittest.skipUnless(Path("/proc/self/cmdline").exists(), "requires Linux procfs")
    def test_resident_queue_joined_legacy_option(self):
        self.check_resident_queue(joined=True)

    def check_resident_queue(self, joined):
        token = uuid.uuid4().hex
        program = (
            "import os,pathlib,time;"
            f"pathlib.Path({str(self.marker)!r}).write_text(str(os.getpid())+' '+str(os.getppid()));"
            f"time.sleep(2);{SESSION}"
        )
        configure(self.data, model="slow", provider="custom", argv=[sys.executable, "-c", program, "{prompt}"])
        queue.enqueue(self.root, data_root=self.data, project_id="sample", task_id="task", model="slow", request_id="watch")
        acquire(self.data, "sample", owner="lead", token=token)
        command = [sys.executable, "-m", "continuity_plane.cli", "worker", "queue", "run",
                   "--data-root", str(self.data), "--project-id", "sample", "--controller", "lead",
                   "--watch", "--interval-seconds", "1"]
        command.extend(["--controller-token=" + token] if joined else ["--controller-token", token])
        with subprocess.Popen(command, env={**os.environ, TOKEN_ENV: uuid.uuid4().hex}, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as runner:
            try:
                deadline = time.monotonic() + 15
                while not self.marker.exists() and runner.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(self.marker.exists())
                self.assertEqual(queue.runner_state(self.data, "sample")["pid"], runner.pid)
                self.assertFalse(b"--controller-token" in Path(f"/proc/{runner.pid}/cmdline").read_bytes())
                worker, supervisor = self.marker.read_text().split()
                for pid in (runner.pid, supervisor, worker):
                    self.assertFalse(token.encode() in Path(f"/proc/{pid}/cmdline").read_bytes())
                self.wait_for_job()
                queue.pause_host(self.data, "end test")
                output, errors = runner.communicate(timeout=10)
                self.assertEqual(runner.returncode, 0)
                self.assertFalse(token.encode() in output + errors)
                for log in self.data.rglob("*"):
                    if log.is_file() and log.suffix in {".log", ".jsonl"}:
                        self.assertFalse(token.encode() in log.read_bytes())
            finally:
                if runner.poll() is None:
                    runner.terminate()

    def test_a_queued_request_starts_a_real_worker(self):
        queue.enqueue(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="task",
            model="fake",
            request_id="first",
            continuation="Read git log first.",
        )
        result = self.run_queue()
        self.assertEqual(result.get("blocked", []), [], result)
        self.assertEqual(len(result.get("launched", [])), 1, result)
        self.wait_for_job()
        self.assertIn("## Continuation\n\nRead git log first.", self.marker.read_text())

    def test_a_retry_on_the_same_model_continues_the_session(self):
        first = dispatch(
            self.root, data_root=self.data, project_id="sample", task_id="task",
            model="fake", background=True,
        )
        self.assertTrue(first["executed"])
        self.wait_for_job()
        self.marker.unlink()
        queue.enqueue(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="task",
            model="fake",
            request_id="retry",
        )
        result = self.run_queue()
        self.assertEqual(result.get("blocked", []), [], result)
        self.assertEqual(len(result.get("launched", [])), 1, result)
        self.wait_for_job()
        self.assertTrue(self.marker.is_file())


class FreshStartTests(unittest.TestCase):
    def test_a_run_that_left_nothing_can_be_restarted(self):
        from continuity_plane.worker_dispatch import _left_work

        with tempfile.TemporaryDirectory() as folder:
            empty = Path(folder) / "thread"
            empty.write_text("")
            self.assertFalse(_left_work({"thread_file": str(empty)}))
            self.assertFalse(_left_work({"thread_file": str(Path(folder) / "missing")}))
            self.assertFalse(_left_work(None))
            empty.write_text("thread-1")
            self.assertTrue(_left_work({"thread_file": str(empty)}))


if __name__ == "__main__":
    unittest.main()
