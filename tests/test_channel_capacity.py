"""Channel attribution, cross-project channel/model capacity gates, queue waiting, and visibility tests."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from tests import allow_any_checkout

from continuity_plane.agent_tools import result as mcp_tool_result
from continuity_plane.cli import main
from continuity_plane.collaboration_registry import add_task, register_project
from continuity_plane.controller_lease import (
    acquire,
    finish_reservation,
    reserve,
)
from continuity_plane.dispatch_health import record as record_health
from continuity_plane.dispatch_queue import enqueue, run as run_queue
from continuity_plane.host_capacity import set_limits as set_host_limits
from continuity_plane.runtime_origin import current
from continuity_plane.worker_dispatch import configure, dispatch, list_jobs


class ChannelCapacityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / "repo-alpha"
        self.root.mkdir()
        self.beta_root = self.tmp / "repo-beta"
        self.beta_root.mkdir()
        self.data = self.tmp / "data"
        self.profile_dir = self.tmp / "provider-profile"
        self.profile_dir.mkdir()
        self.outbox_dir = self.tmp / "outbox"
        self.outbox_dir.mkdir()
        patcher = mock.patch.dict(
            os.environ,
            {
                "CONTINUITY_DATA_ROOT": str(self.data),
                "CONTINUITY_PROVIDER_PROFILE": str(self.profile_dir),
                "CONTINUITY_OUTBOX_ROOT": str(self.outbox_dir),
                "TMPDIR": str(self.tmp),
            },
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
            "CONTINUITY_CONTROLLER_TOKEN_FILE",
        ):
            os.environ.pop(key, None)
        register_project(self.data, project_id="alpha", control_root=self.root)
        register_project(self.data, project_id="beta", control_root=self.beta_root)
        allow_any_checkout(self.data, "alpha")
        allow_any_checkout(self.data, "beta")

    def add_card(
        self,
        task_id: str,
        *,
        project_id: str = "alpha",
        assignee: str = "worker",
    ):
        worktree = self.root if project_id == "alpha" else self.beta_root
        return add_task(
            self.data,
            project_id=project_id,
            task_id=task_id,
            lane_id="main",
            mode="patch",
            priority="p1",
            title=f"Card {task_id}",
            objective="Verify channel capacity gates",
            next_action="Run bounded worker",
            exit_criteria=["PASS"],
            assignee=assignee,
            worktree=worktree,
            body="Execute bounded synthetic test step.",
        )

    def cli(self, *argv: str):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(list(argv))
        text = out.getvalue().strip()
        try:
            return code, json.loads(text)
        except ValueError:
            return code, text

    def configure_custom(
        self,
        model: str,
        code: str = "import json; print(json.dumps({'type': 'turn.completed'}))",
        *,
        profile_provider: str = "codex",
        provider_model: str | None = None,
        channel: str | None = None,
        account: str | None = None,
    ):
        argv = [
            "worker",
            "configure",
            "--data-root",
            str(self.data),
            "--model",
            model,
            "--provider",
            "custom",
            "--profile-provider",
            profile_provider,
            "--argv-json",
            json.dumps([sys.executable, "-c", code, "{effort}"]),
            "--resume-argv-json",
            json.dumps([sys.executable, "-c", code, "{thread_id}"]),
        ]
        if provider_model is not None:
            argv += ["--provider-model", provider_model]
        if channel is not None:
            argv += ["--channel", channel]
        if account is not None:
            argv += ["--account", account]
        rc, payload = self.cli(*argv)
        self.assertEqual(rc, 0)
        return payload

    def test_channel_derivation_distinguishes_providers_and_models(self):
        from continuity_plane.channel_capacity import channel_of

        cases = [
            ({"provider": "codex", "provider_model": "zai/glm-5.1"}, "glm"),
            ({"provider": "codex", "provider_model": "deepseek/deepseek-reasoner"}, "deepseek"),
            ({"provider": "codex", "provider_model": "deepseek-chat"}, "deepseek"),
            ({"provider": "codex", "provider_model": "xai/grok-4"}, "grok"),
            ({"provider": "codex", "provider_model": "gpt-5.4"}, "gpt"),
            ({"provider": "codex", "model": "sol", "provider_model": "sol"}, "gpt"),
            ({"provider": "antigravity", "provider_model": "gemini-4-carbon"}, "gemini"),
            ({"provider": "antigravity", "provider_model": "claude-opus-4-6-thinking"}, "agclaude"),
            ({"provider": "antigravity", "provider_model": "claude-sonnet-4-6"}, "agclaude"),
            ({"provider": "antigravity", "provider_model": "gpt-oss-120b"}, "antigravity"),
            ({"provider": "claude", "provider_model": "claude-opus-4-6"}, "claude"),
            ({"provider": "claude", "provider_model": "claude-sonnet-4-6"}, "claude"),
            ({"provider": "claude", "provider_model": "primary"}, "claude"),
            ({"provider": "claude", "provider_model": "zai/glm-5"}, "glm"),
            (
                {
                    "provider": "custom",
                    "profile_provider": "codex",
                    "provider_model": "deepseek-v3",
                },
                "deepseek",
            ),
            (
                {
                    "provider": "custom",
                    "executable": "agy",
                    "provider_model": "claude-sonnet-4-6",
                },
                "agclaude",
            ),
            ({"provider": "codex", "provider_model": "unknown-vendor/model-x"}, "other"),
            (
                {
                    "provider": "codex",
                    "provider_model": "gpt-5.4",
                    "channel": "Custom-Route",
                },
                "custom-route",
            ),
        ]
        for profile, expected in cases:
            with self.subTest(profile=profile):
                self.assertEqual(channel_of(profile), expected)

    def test_worker_configure_channel_persists_clears_and_validates(self):
        from continuity_plane.channel_capacity import channel_of

        first = self.configure_custom(
            "gateway-a", provider_model="vendor/model-a", channel="DeepSeek"
        )
        self.assertEqual(first["channel"], "deepseek")
        self.assertEqual(channel_of(first), "deepseek")

        # Reconfiguring without --channel preserves the declared channel.
        second = self.configure_custom("gateway-a", provider_model="gpt-5.4")
        self.assertEqual(second["channel"], "deepseek")
        self.assertEqual(channel_of(second), "deepseek")

        # Passing an empty string clears the explicit channel back to derived.
        cleared = self.configure_custom(
            "gateway-a", provider_model="gpt-5.4", channel=""
        )
        self.assertNotIn("channel", cleared)
        self.assertEqual(channel_of(cleared), "gpt")

        for unsafe in (
            "owner@example.com",
            "bad space",
            "bad:colon",
            "sk-secret12345678901234567890",
        ):
            with self.assertRaisesRegex(ValueError, "channel must be a short label"):
                configure(
                    self.data,
                    model="gateway-a",
                    provider="custom",
                    channel=unsafe,
                    argv=[sys.executable, "-c", "pass"],
                )

    def test_lease_channel_and_model_limits_preserve_outer_client_cap(self):
        sol = self.configure_custom("sol", provider_model="gpt-5.4")
        terra = self.configure_custom("terra", provider_model="gpt-5.3-codex")
        glm = self.configure_custom("glm", provider_model="zai/glm-5.1")
        deepseek = self.configure_custom(
            "deepseek", provider_model="deepseek/deepseek-reasoner"
        )

        _, lease = self.cli(
            "controller",
            "acquire",
            "--data-root",
            str(self.data),
            "--project-id",
            "alpha",
            "--owner",
            "ctrl",
            "--client-limit",
            "codex=3",
            "--channel-limit",
            "gpt=2",
            "--model-limit",
            "sol=1",
            "--channel-limit",
            "glm=0",
        )
        token = lease["token"]
        self.assertEqual(
            lease["client_limits"],
            {
                "codex": 3,
                "channel:gpt": 2,
                "model:sol": 1,
                "channel:glm": 0,
            },
        )

        # glm=0 pauses new glm dispatches immediately with 0/0 and next steps.
        with self.assertRaisesRegex(
            ValueError, r"channel:glm dispatch capacity is full \(0/0\).*--enqueue"
        ):
            reserve(
                self.data,
                "alpha",
                task_id="t-glm",
                job_id="job-glm",
                owner="ctrl",
                token=token,
                profile=glm,
            )

        # First sol reservation succeeds (sol 1/1, gpt 1/2, codex 1/3).
        reserve(
            self.data,
            "alpha",
            task_id="t-sol-1",
            job_id="job-sol-1",
            owner="ctrl",
            token=token,
            profile=sol,
        )
        # Second sol reservation hits model:sol=1 even though channel:gpt=2 has room.
        with self.assertRaisesRegex(
            ValueError, r"model:sol dispatch capacity is full \(1/1\); channel=gpt"
        ):
            reserve(
                self.data,
                "alpha",
                task_id="t-sol-2",
                job_id="job-sol-2",
                owner="ctrl",
                token=token,
                profile=sol,
            )

        # Terra (also channel gpt) succeeds up to channel:gpt=2 (gpt 2/2, codex 2/3).
        reserve(
            self.data,
            "alpha",
            task_id="t-terra-1",
            job_id="job-terra-1",
            owner="ctrl",
            token=token,
            profile=terra,
        )
        with self.assertRaisesRegex(
            ValueError, r"channel:gpt dispatch capacity is full \(2/2\)"
        ):
            reserve(
                self.data,
                "alpha",
                task_id="t-terra-2",
                job_id="job-terra-2",
                owner="ctrl",
                token=token,
                profile=terra,
            )

        # DeepSeek (separate channel on codex) takes the 3rd codex slot (codex 3/3).
        reserve(
            self.data,
            "alpha",
            task_id="t-ds-1",
            job_id="job-ds-1",
            owner="ctrl",
            token=token,
            profile=deepseek,
        )
        # Outer codex=3 cap still acts as the outer ceiling across channels.
        with self.assertRaisesRegex(
            ValueError, r"codex project dispatch capacity is full \(3/3\)"
        ):
            reserve(
                self.data,
                "alpha",
                task_id="t-ds-2",
                job_id="job-ds-2",
                owner="ctrl",
                token=token,
                profile=deepseek,
            )

    def test_cross_project_host_counting_for_lease_and_host_capacity(self):
        ds = self.configure_custom(
            "deepseek", provider_model="deepseek/deepseek-chat"
        )
        lease_a = acquire(
            self.data,
            "alpha",
            owner="ctrl-a",
            client_limits={"codex": 10, "channel:deepseek": 2},
        )
        lease_b = acquire(
            self.data,
            "beta",
            owner="ctrl-b",
            client_limits={"codex": 10},
        )

        # 1 running job in alpha + 1 running job in beta = 2 host-wide deepseek jobs.
        reserve(
            self.data,
            "alpha",
            task_id="a-1",
            job_id="job-a1",
            owner="ctrl-a",
            token=lease_a["token"],
            profile=ds,
        )
        reserve(
            self.data,
            "beta",
            task_id="b-1",
            job_id="job-b1",
            owner="ctrl-b",
            token=lease_b["token"],
            profile=ds,
        )

        # Alpha's lease counts beta's live job on the same host and refuses the 3rd.
        with self.assertRaisesRegex(
            ValueError,
            r"channel:deepseek dispatch capacity is full \(2/2\).*active_by_project=alpha:1,beta:1",
        ):
            reserve(
                self.data,
                "alpha",
                task_id="a-2",
                job_id="job-a2",
                owner="ctrl-a",
                token=lease_a["token"],
                profile=ds,
            )

        # Setting host-capacity enforces channel:deepseek=2 on beta too (even without it in beta's lease).
        rc, host_view = self.cli(
            "controller",
            "host-capacity",
            "--data-root",
            str(self.data),
            "--project-id",
            "alpha",
            "--owner",
            "ctrl-a",
            "--token",
            lease_a["token"],
            "--channel-limit",
            "deepseek=2",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(host_view["limits"]["channel:deepseek"], 2)

        with self.assertRaisesRegex(
            ValueError,
            r"host-wide channel:deepseek dispatch capacity is full \(2/2\)",
        ):
            reserve(
                self.data,
                "beta",
                task_id="b-2",
                job_id="job-b2",
                owner="ctrl-b",
                token=lease_b["token"],
                profile=ds,
            )

        # Removing the host limit allows beta (whose own lease only caps codex=10) to proceed.
        rc, after_remove = self.cli(
            "controller",
            "host-capacity",
            "--data-root",
            str(self.data),
            "--project-id",
            "alpha",
            "--owner",
            "ctrl-a",
            "--token",
            lease_a["token"],
            "--remove-limit",
            "channel:deepseek",
        )
        self.assertEqual(rc, 0)
        self.assertFalse(after_remove["enabled"])
        reserve(
            self.data,
            "beta",
            task_id="b-2",
            job_id="job-b2",
            owner="ctrl-b",
            token=lease_b["token"],
            profile=ds,
        )

    def test_queue_waits_on_full_channel_or_model_and_launches_when_slot_opens(self):
        marker = self.tmp / "ran.txt"
        ds = self.configure_custom(
            "deepseek",
            f"import json, pathlib; pathlib.Path({str(marker)!r}).write_text('done'); "
            "print(json.dumps({'type': 'turn.completed'}))",
            provider_model="deepseek-chat",
        )
        lease = acquire(
            self.data,
            "alpha",
            owner="ctrl",
            client_limits={"codex": 10, "channel:deepseek": 1},
        )
        # Hold the single deepseek slot from project beta (cross-project!).
        reserve(
            self.data,
            "beta",
            task_id="other-live",
            job_id="job-beta-live",
            owner="ctrl",
            token=None,
            profile=ds,
        )

        self.add_card("queued-card", project_id="alpha", assignee="worker-deepseek")
        enqueued = enqueue(
            self.root,
            data_root=self.data,
            project_id="alpha",
            task_id="queued-card",
            model="deepseek",
            assignee="worker-deepseek",
            controller="ctrl",
        )
        first_pass = run_queue(
            self.root,
            data_root=self.data,
            project_id="alpha",
            controller="ctrl",
            controller_token=lease["token"],
        )
        self.assertEqual(first_pass["launched"], [])
        self.assertEqual(len(first_pass["waiting"]), 1)
        self.assertEqual(first_pass["waiting"][0]["gate"], "dispatch capacity is full")
        self.assertIn("channel:deepseek", first_pass["waiting"][0]["reason"])
        self.assertFalse(marker.exists())

        # Clear retry_not_before and release beta's reservation; next queue pass launches!
        queue_file = self.data / "projects" / "alpha" / "dispatch-queue.json"
        qdoc = json.loads(queue_file.read_text())
        qdoc["items"][0]["retry_not_before"] = None
        queue_file.write_text(json.dumps(qdoc))
        finish_reservation(self.data, "beta", "other-live", "job-beta-live", force=True)

        second_pass = run_queue(
            self.root,
            data_root=self.data,
            project_id="alpha",
            controller="ctrl",
            controller_token=lease["token"],
        )
        self.assertEqual(len(second_pass["launched"]), 1)
        self.assertEqual(
            second_pass["launched"][0]["request_id"], enqueued["request_id"]
        )
        import time

        job_id = second_pass["launched"][0]["job_id"]
        result_file = (
            self.data / "projects" / "alpha" / "worker-jobs" / job_id / "result.json"
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not result_file.exists():
            time.sleep(0.05)
        self.assertTrue(marker.exists())

    def test_status_and_worker_jobs_show_channels_models_and_paused_accounts(self):
        sol = self.configure_custom(
            "sol", provider_model="gpt-5.4", account="acct-gpt"
        )
        self.configure_custom(
            "terra", provider_model="gpt-5.3-codex", account="acct-gpt"
        )
        ds = self.configure_custom(
            "deepseek", provider_model="deepseek/deepseek-chat"
        )
        self.configure_custom(
            "ag-opus",
            profile_provider="antigravity",
            provider_model="claude-opus-4-6-thinking",
        )
        self.add_card("done-card", project_id="alpha", assignee="worker-deepseek")
        lease = acquire(
            self.data,
            "alpha",
            owner="ctrl",
            client_limits={
                "codex": 14,
                "channel:gpt": 5,
                "model:sol": 3,
                "channel:deepseek": 3,
                "channel:agclaude": 2,
            },
        )
        # Run one real job to completion so worker jobs has an item with channel attribution.
        finished = dispatch(
            self.root,
            data_root=self.data,
            project_id="alpha",
            task_id="done-card",
            model="deepseek",
            assignee="worker-deepseek",
            controller="ctrl",
            controller_token=lease["token"],
        )
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(finished["channel"], "deepseek")

        # Hold one live reservation on sol in alpha and one on deepseek in beta.
        reserve(
            self.data,
            "alpha",
            task_id="live-sol",
            job_id="job-live-sol",
            owner="ctrl",
            token=lease["token"],
            profile=sol,
        )
        reserve(
            self.data,
            "beta",
            task_id="live-ds-beta",
            job_id="job-live-ds",
            owner="ctrl",
            token=None,
            profile=ds,
        )

        # Record an account-wide quota pause on acct-gpt.
        reset_at = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        record_health(
            self.data,
            "alpha",
            current("codex"),
            "sol",
            {
                "failure_class": "quota-exhausted",
                "available_at": reset_at,
                "reason": "5h quota window reached",
            },
            task_id="done-card",
            attempt_id="job-prev",
            account="acct-gpt",
        )

        rc, status_json = self.cli(
            "controller",
            "status",
            "--data-root",
            str(self.data),
            "--project-id",
            "alpha",
            "--owner",
            "ctrl",
            "--token",
            lease["token"],
        )
        self.assertEqual(rc, 0)
        by_channel = {c["channel"]: c for c in status_json["channel_capacity"]}
        self.assertEqual(by_channel["gpt"]["live"], 1)
        self.assertEqual(by_channel["gpt"]["limit"], 5)
        self.assertEqual(by_channel["gpt"]["paused_accounts"], ["acct-gpt"])
        self.assertEqual(by_channel["deepseek"]["live"], 1)
        self.assertEqual(by_channel["deepseek"]["project_live"], 0)
        self.assertEqual(by_channel["deepseek"]["limit"], 3)
        self.assertEqual(by_channel["deepseek"]["projects"], {"beta": 1})
        self.assertEqual(by_channel["agclaude"]["live"], 0)
        self.assertEqual(by_channel["agclaude"]["limit"], 2)

        by_model = {m["model"]: m for m in status_json["model_capacity"]}
        self.assertEqual(by_model["sol"]["live"], 1)
        self.assertEqual(by_model["sol"]["limit"], 3)
        self.assertTrue(by_model["sol"]["paused"])
        self.assertEqual(len(status_json["account_pauses"]), 1)
        self.assertEqual(status_json["account_pauses"][0]["account"], "acct-gpt")
        self.assertEqual(status_json["account_pauses"][0]["channels"], ["gpt"])

        rc, status_brief = self.cli(
            "controller",
            "status",
            "--data-root",
            str(self.data),
            "--project-id",
            "alpha",
            "--format",
            "brief",
        )
        self.assertEqual(rc, 0)
        self.assertIn("channels:", status_brief)
        self.assertIn("gpt 1/5 [paused:acct-gpt]", status_brief)
        self.assertIn("deepseek 1/3", status_brief)
        self.assertIn("models: deepseek 1/-, sol 1/3 [paused]", status_brief)
        self.assertIn("account-paused: acct-gpt", status_brief)

        jobs_json = list_jobs(self.data, project_id="alpha")
        self.assertEqual(jobs_json["items"][0]["channel"], "deepseek")
        jobs_channels = {c["channel"]: c for c in jobs_json["channel_capacity"]}
        self.assertEqual(jobs_channels["gpt"]["live"], 1)
        self.assertEqual(jobs_channels["gpt"]["limit"], 5)
        self.assertEqual(jobs_json["account_pauses"][0]["account"], "acct-gpt")

        mcp_brief = mcp_tool_result("continuity_worker_jobs", {"project_id": "alpha"})
        brief_text = mcp_brief["content"][0]["text"]
        self.assertIn("channels:", brief_text)
        self.assertIn("gpt 1/5 [paused:acct-gpt]", brief_text)
        self.assertIn("account-paused: acct-gpt", brief_text)
        self.assertIn("channel=deepseek model=deepseek", brief_text)

    def test_fallback_skips_adapter_whose_channel_is_at_capacity(self):
        ran_deepseek = self.tmp / "ran-deepseek.txt"
        self.configure_custom(
            "sol",
            "print('502 Bad Gateway', flush=True); raise SystemExit(1)",
            provider_model="gpt-5.4",
        )
        terra = self.configure_custom(
            "terra",
            "raise SystemExit('terra should have been skipped because channel:gpt is full')",
            provider_model="gpt-5.3-codex",
        )
        self.configure_custom(
            "deepseek",
            f"import json, pathlib; pathlib.Path({str(ran_deepseek)!r}).write_text('ok'); "
            "print(json.dumps({'type': 'turn.completed'}))",
            provider_model="deepseek-chat",
        )
        set_host_limits(self.data, {"channel:gpt": 1, "channel:deepseek": 2})
        # Hold the single gpt slot on project beta so replacing sol's slot still leaves gpt at 1/1!
        reserve(
            self.data,
            "beta",
            task_id="beta-gpt",
            job_id="job-beta-gpt",
            owner="ctrl",
            token=None,
            profile=terra,
        )
        # Allow sol to start by raising gpt to 2, then tightening to 1 while sol runs?
        # Even simpler: cap model:terra=0 (or hold 1 gpt slot on beta with channel:gpt=2 while sol runs,
        # and have a 2nd beta gpt slot appear before fallback, or cap model:terra=0).
        # Let's test channel:gpt=1 by having sol start on channel custom-primary and fall back across terra (gpt 1/1 full) -> deepseek!
        self.configure_custom(
            "primary",
            "print('502 Bad Gateway', flush=True); raise SystemExit(1)",
            channel="primary",
        )
        self.add_card("fb-card", project_id="alpha", assignee="worker-primary")
        outcome = dispatch(
            self.root,
            data_root=self.data,
            project_id="alpha",
            task_id="fb-card",
            model="primary",
            assignee="worker-primary",
            fallback_models=("terra", "deepseek"),
            rate_limit_retries=0,
        )
        self.assertEqual(outcome["status"], "completed")
        self.assertEqual(outcome["model"], "deepseek")
        self.assertTrue(ran_deepseek.exists())

    def test_default_behavior_and_actionable_limit_syntax_errors(self):
        # Default lease without channel flags remains {"codex": 5}.
        default_lease = acquire(self.data, "alpha", owner="ctrl")
        self.assertEqual(default_lease["client_limits"], {"codex": 5})

        # Common migration typos give actionable CLI guidance.
        with self.assertRaisesRegex(
            ValueError, r"channel:gpt=5.*--channel-limit gpt=5"
        ):
            self.cli(
                "controller",
                "acquire",
                "--data-root",
                str(self.data),
                "--project-id",
                "beta",
                "--owner",
                "ctrl",
                "--client-limit",
                "gpt=5",
            )
        with self.assertRaisesRegex(
            ValueError, r"model:sol=3.*--model-limit sol=3"
        ):
            self.cli(
                "controller",
                "acquire",
                "--data-root",
                str(self.data),
                "--project-id",
                "beta",
                "--owner",
                "ctrl",
                "--client-limit",
                "model.sol=3",
            )

    def test_auto_model_selection_prefers_channel_with_available_capacity(self):
        sol = self.configure_custom("sol", provider_model="gpt-5.4")
        self.configure_custom("sonnet", profile_provider="claude", provider_model="claude-sonnet-4-6")
        self.configure_custom("grok", provider_model="xai/grok-4")
        self.configure_custom("glm", provider_model="zai/glm-5.1")
        set_host_limits(
            self.data,
            {
                "channel:gpt": 1,
                "channel:claude": 0,
                "channel:grok": 0,
                "channel:glm": 2,
            },
        )
        # Fill channel:gpt on beta; claude and grok are at 0/0; only glm has capacity!
        reserve(
            self.data,
            "beta",
            task_id="beta-sol",
            job_id="job-beta-sol",
            owner="ctrl",
            token=None,
            profile=sol,
        )
        self.add_card("auto-card", project_id="alpha", assignee="worker-glm")
        preview = dispatch(
            self.root,
            data_root=self.data,
            project_id="alpha",
            task_id="auto-card",
            model="auto",
            assignee="worker-glm",
            dry_run=True,
        )
        self.assertEqual(preview["model"], "glm")
        self.assertEqual(preview["channel"], "glm")

    def test_lost_job_in_sibling_project_is_reaped_before_channel_gate(self):
        from continuity_plane.collaboration_registry import (
            _atomic_write,
            project_data_dir,
        )

        ds = self.configure_custom("deepseek", provider_model="deepseek-chat")
        lease = acquire(
            self.data,
            "alpha",
            owner="ctrl",
            client_limits={"codex": 10, "channel:deepseek": 1},
        )
        # Seed a crashed running job in sibling project beta holding the single deepseek slot.
        self.add_card("ghost-beta", project_id="beta", assignee="worker-deepseek")
        stale_ts = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        beta_dir = project_data_dir(self.data, "beta")
        job_id = "job-0123456789abcdef"
        job_dir = beta_dir / "worker-jobs" / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        job_doc = {
            "job_id": job_id,
            "task_id": "ghost-beta",
            "project_id": "beta",
            "data_root": str(self.data),
            "model": "deepseek",
            "channel": "deepseek",
            "assignee": "worker-deepseek",
            "status": "running",
            "job_status": "running",
            "dispatched_at": stale_ts,
            "started_at": stale_ts,
            "runner_pid": 99999999,
            "runner_identity": "gone:1",
            "runner_host": os.uname().nodename,
            "job_dir": str(job_dir),
            "profile": ds,
        }
        _atomic_write(job_dir / "job.json", job_doc)
        _atomic_write(beta_dir / "worker-jobs.json", {"ghost-beta": job_doc})
        _atomic_write(beta_dir / "worker-job-history.json", {job_id: job_doc})
        reserve(
            self.data,
            "beta",
            task_id="ghost-beta",
            job_id=job_id,
            owner="ctrl",
            token=None,
            profile=ds,
        )

        # Dispatching in alpha reaps beta's dead job and succeeds under channel:deepseek=1!
        self.add_card("alpha-live", project_id="alpha", assignee="worker-deepseek")
        outcome = dispatch(
            self.root,
            data_root=self.data,
            project_id="alpha",
            task_id="alpha-live",
            model="deepseek",
            assignee="worker-deepseek",
            controller="ctrl",
            controller_token=lease["token"],
        )
        self.assertEqual(outcome["status"], "completed")


if __name__ == "__main__":
    unittest.main()
