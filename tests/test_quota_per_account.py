"""Per-account quota pause, sibling-adapter blocking, and reset auto-resume tests."""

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

from tests import allow_any_checkout
from unittest import mock

from continuity_plane.cli import main
from continuity_plane.collaboration_registry import (
    add_task,
    list_changes,
    register_project,
)
from continuity_plane.dispatch_health import (
    _path as legacy_model_path,
    clear as clear_health,
    record as record_health,
    require_available,
    show as show_health,
)
from continuity_plane.runtime_origin import current
from continuity_plane.worker_dispatch import configure, dispatch


class QuotaPerAccountTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / "repo"
        self.root.mkdir()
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
        ):
            os.environ.pop(key, None)
        register_project(self.data, project_id="sample", control_root=self.root)
        # These cases exercise quota gates; the worktree guard has its own suite.
        allow_any_checkout(self.data, "sample")

    def add_card(self, task_id: str, assignee: str = "worker"):
        return add_task(
            self.data,
            project_id="sample",
            task_id=task_id,
            lane_id="lane",
            mode="patch",
            priority="p1",
            title=f"Card {task_id}",
            objective="Verify quota per account",
            next_action="Run worker",
            exit_criteria=["PASS"],
            assignee=assignee,
            worktree=self.root,
            body="Execute bounded verification task.",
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

    def configure_custom(self, model: str, code: str, *, account: str | None = None):
        argv = [
            "worker",
            "configure",
            "--data-root",
            str(self.data),
            "--model",
            model,
            "--provider",
            "custom",
            "--argv-json",
            json.dumps([sys.executable, "-c", code, "{effort}"]),
            "--resume-argv-json",
            json.dumps([sys.executable, "-c", "pass", "{thread_id}"]),
        ]
        if account is not None:
            argv += ["--account", account]
        code_rc, payload = self.cli(*argv)
        self.assertEqual(code_rc, 0)
        return payload

    def resumed_events(self):
        return [
            row
            for row in list_changes(self.data, project_id="sample")["changes"]
            if row["event"] == "dispatch.health-resumed"
        ]

    def test_quota_exhausted_with_reset_pauses_account_models_and_autoresumes_with_reason(
        self,
    ):
        t0 = datetime(2026, 11, 28, 15, 0, 0, tzinfo=UTC)
        reset_at = datetime(2026, 11, 28, 16, 0, 0, tzinfo=UTC)
        before_reset = datetime(2026, 11, 28, 15, 30, 0, tzinfo=UTC)
        after_reset = datetime(2026, 11, 28, 16, 0, 1, tzinfo=UTC)

        ran_terra = self.tmp / "terra-ran"
        ran_sol_after = self.tmp / "sol-ran"
        ran_other = self.tmp / "other-ran"

        self.configure_custom(
            "sol",
            "print('Weekly Limit Exhausted. Your limit will reset at 2026-11-28 16:00:00 +00:00');"
            "raise SystemExit(1)",
            account="shared-pool",
        )
        self.configure_custom(
            "terra",
            f"import json,pathlib;pathlib.Path({str(ran_terra)!r}).write_text('ok');"
            "print(json.dumps({'type':'turn.completed'}))",
            account="shared-pool",
        )
        self.configure_custom(
            "sonnet",
            f"import json,pathlib;pathlib.Path({str(ran_other)!r}).write_text('ok');"
            "print(json.dumps({'type':'turn.completed'}))",
            account="separate-pool",
        )

        self.add_card("card-sol-1", assignee="worker-sol")
        self.add_card("card-sol-2", assignee="worker-sol")
        self.add_card("card-terra", assignee="worker-terra")
        self.add_card("card-other", assignee="worker-sonnet")

        with (
            mock.patch("continuity_plane.retry_policy.datetime") as retry_dt,
            mock.patch("continuity_plane.dispatch_health._now", return_value=t0),
        ):
            retry_dt.now.return_value = t0
            retry_dt.fromisoformat.side_effect = datetime.fromisoformat
            failed = dispatch(
                self.root,
                data_root=self.data,
                project_id="sample",
                task_id="card-sol-1",
                model="sol",
                assignee="worker-sol",
            )
        self.assertEqual(failed["failure_class"], "quota-exhausted")
        self.assertEqual(failed["available_at"], reset_at.isoformat())

        with mock.patch(
            "continuity_plane.dispatch_health._now", return_value=before_reset
        ):
            with self.assertRaisesRegex(
                ValueError,
                r"account=shared-pool.*reset=2026-11-28T16:00:00\+00:00",
            ):
                dispatch(
                    self.root,
                    data_root=self.data,
                    project_id="sample",
                    task_id="card-sol-2",
                    model="sol",
                    assignee="worker-sol",
                )
            with self.assertRaisesRegex(
                ValueError,
                r"account=shared-pool.*reset=2026-11-28T16:00:00\+00:00",
            ):
                dispatch(
                    self.root,
                    data_root=self.data,
                    project_id="sample",
                    task_id="card-terra",
                    model="terra",
                    assignee="worker-terra",
                )
            self.assertFalse(ran_terra.exists())

            other_result = dispatch(
                self.root,
                data_root=self.data,
                project_id="sample",
                task_id="card-other",
                model="sonnet",
                assignee="worker-sonnet",
            )
            self.assertEqual(other_result["status"], "completed")
            self.assertTrue(ran_other.exists())

            shown_before = show_health(self.data, "sample", now=before_reset)["items"]
            self.assertEqual(len(shown_before), 1)
            self.assertEqual(shown_before[0]["account"], "shared-pool")
            self.assertEqual(shown_before[0]["models"], ["sol", "terra"])
            self.assertTrue(shown_before[0]["effective_paused"])
            self.assertEqual(self.resumed_events(), [])

        # Reconfigure sol to succeed after reset so both models can run once reset passes.
        self.configure_custom(
            "sol",
            f"import json,pathlib;pathlib.Path({str(ran_sol_after)!r}).write_text('ok');"
            "print(json.dumps({'type':'turn.completed'}))",
        )

        with mock.patch(
            "continuity_plane.dispatch_health._now", return_value=after_reset
        ):
            terra_ok = dispatch(
                self.root,
                data_root=self.data,
                project_id="sample",
                task_id="card-terra",
                model="terra",
                assignee="worker-terra",
            )
            self.assertEqual(terra_ok["status"], "completed")
            self.assertTrue(ran_terra.exists())

            sol_ok = dispatch(
                self.root,
                data_root=self.data,
                project_id="sample",
                task_id="card-sol-2",
                model="sol",
                assignee="worker-sol",
            )
            self.assertEqual(sol_ok["status"], "completed")
            self.assertTrue(ran_sol_after.exists())

            events = self.resumed_events()
            self.assertEqual(len(events), 1)
            event = events[0]
            self.assertEqual(event["account"], "shared-pool")
            self.assertEqual(event["models"], ["sol", "terra"])
            self.assertEqual(event["failure_class"], "quota-exhausted")
            self.assertEqual(event["available_at"], reset_at.isoformat())
            self.assertEqual(event["resumed_at"], after_reset.isoformat())
            self.assertEqual(event["task_id"], "card-sol-1")
            self.assertIn("automatic resume after reset", event["reason"])
            self.assertIn("account shared-pool", event["reason"])
            self.assertIn("Weekly Limit Exhausted", event["reason"])

            shown_after = show_health(self.data, "sample", now=after_reset)["items"]
            self.assertEqual(shown_after[0]["status"], "expired")
            self.assertFalse(shown_after[0]["effective_paused"])
            self.assertIn("automatic resume after reset", shown_after[0]["resume_reason"])

    def test_quota_exhausted_without_reset_stays_paused_until_clear(self):
        t0 = datetime(2026, 11, 28, 15, 0, 0, tzinfo=UTC)
        later = t0 + timedelta(days=3)

        self.configure_custom(
            "sol",
            "print('Quota exhausted for current cycle');raise SystemExit(1)",
            account="shared-pool",
        )
        self.configure_custom("terra", "pass", account="shared-pool")
        self.add_card("c1", assignee="worker-sol")
        self.add_card("c2", assignee="worker-terra")

        with mock.patch("continuity_plane.dispatch_health._now", return_value=t0):
            failed = dispatch(
                self.root,
                data_root=self.data,
                project_id="sample",
                task_id="c1",
                model="sol",
                assignee="worker-sol",
            )
        self.assertEqual(failed["failure_class"], "quota-exhausted")
        self.assertIsNone(failed["available_at"])

        with mock.patch("continuity_plane.dispatch_health._now", return_value=later):
            with self.assertRaisesRegex(ValueError, r"account=shared-pool.*reset=unknown"):
                dispatch(
                    self.root,
                    data_root=self.data,
                    project_id="sample",
                    task_id="c2",
                    model="terra",
                    assignee="worker-terra",
                )
            self.assertEqual(self.resumed_events(), [])

            rc, cleared = self.cli(
                "dispatch-health",
                "clear",
                "--data-root",
                str(self.data),
                "--project-id",
                "sample",
                "--account",
                "shared-pool",
                "--reason",
                "verified manual quota reset",
                "--format",
                "json",
            )
            self.assertEqual(rc, 0)
            self.assertEqual(cleared["cleared"][0]["account"], "shared-pool")

            ok = dispatch(
                self.root,
                data_root=self.data,
                project_id="sample",
                task_id="c2",
                model="terra",
                assignee="worker-terra",
            )
            self.assertEqual(ok["status"], "completed")

    def test_legacy_per_model_records_and_non_quota_failures_stay_compatible(self):
        origin = current("custom")
        t0 = datetime(2026, 11, 28, 15, 0, 0, tzinfo=UTC)
        reset_at = datetime(2026, 11, 28, 16, 0, 0, tzinfo=UTC)
        after_reset = datetime(2026, 11, 28, 16, 5, 0, tzinfo=UTC)

        # Write a legacy per-model record before configuring an account on terra.
        legacy_file = legacy_model_path(self.data, "sample", origin, "terra")
        legacy_file.parent.mkdir(parents=True, exist_ok=True)
        legacy_file.write_text(
            json.dumps(
                {
                    "failure_class": "quota-exhausted",
                    "available_at": reset_at.isoformat(),
                    "origin": origin,
                    "model": "terra",
                    "basis": "observed worker error; no subscription query",
                    "reason": "legacy per-model pause",
                    "task_id": "legacy-card",
                    "observed_at": t0.isoformat(),
                    "status": "paused",
                }
            ),
            encoding="utf-8",
        )

        self.configure_custom("sol", "pass", account="shared-pool")
        self.configure_custom("terra", "pass", account="shared-pool")

        # Legacy per-model pause on terra still blocks terra before reset, without blocking sol.
        require_available(self.data, "sample", origin, "sol", now=t0)
        with self.assertRaisesRegex(ValueError, "legacy per-model pause"):
            require_available(self.data, "sample", origin, "terra", now=t0)

        # Past reset, legacy per-model pause auto-resumes and logs a reason event.
        require_available(self.data, "sample", origin, "terra", now=after_reset)
        events = self.resumed_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["model"], "terra")
        self.assertNotIn("account", events[0])
        self.assertIn("legacy per-model pause", events[0]["reason"])

        # Model-level capacity overload on sol does not pause sibling terra.
        record_health(
            self.data,
            "sample",
            origin,
            "sol",
            {
                "failure_class": "capacity",
                "available_at": (after_reset + timedelta(minutes=10)).isoformat(),
                "reason": "model overloaded",
            },
            now=after_reset,
        )
        with self.assertRaisesRegex(ValueError, "capacity"):
            require_available(self.data, "sample", origin, "sol", now=after_reset)
        require_available(self.data, "sample", origin, "terra", now=after_reset)

        cleared = clear_health(
            self.data, "sample", origin, "sol", "capacity cleared"
        )
        self.assertEqual(cleared["status"], "reconciled")
        require_available(self.data, "sample", origin, "sol", now=after_reset)

    def test_configure_account_persists_clears_and_rejects_unsafe_values(self):
        first = self.configure_custom("sol", "pass", account="team-alpha")
        self.assertEqual(first["account"], "team-alpha")

        # Reconfiguring without --account preserves the declared account label.
        second = self.configure_custom("sol", "pass")
        self.assertEqual(second["account"], "team-alpha")

        # Explicit empty string clears the account label.
        cleared = self.configure_custom("sol", "pass", account="")
        self.assertNotIn("account", cleared)

        for unsafe in ("user@example.com", "bad space", "sk-secret12345678901234567890"):
            with self.assertRaisesRegex(ValueError, "account must be an opaque label"):
                configure(
                    self.data,
                    model="sol",
                    provider="custom",
                    account=unsafe,
                    argv=[sys.executable, "-c", "pass"],
                )

    def test_fallback_skips_sibling_adapter_on_exhausted_account(self):
        fell_to_terra = self.tmp / "terra"
        fell_to_sonnet = self.tmp / "sonnet"

        self.configure_custom(
            "sol",
            "print('Weekly Limit Exhausted. Your limit will reset at 2099-01-01 00:00:00 +00:00');"
            "raise SystemExit(1)",
            account="shared-pool",
        )
        self.configure_custom(
            "terra",
            f"import pathlib;pathlib.Path({str(fell_to_terra)!r}).write_text('x')",
            account="shared-pool",
        )
        self.configure_custom(
            "sonnet",
            f"import json,pathlib;pathlib.Path({str(fell_to_sonnet)!r}).write_text('x');"
            "print(json.dumps({'type':'turn.completed'}))",
            account="backup-pool",
        )
        self.add_card("fallback-card", assignee="worker-sol")

        result = dispatch(
            self.root,
            data_root=self.data,
            project_id="sample",
            task_id="fallback-card",
            model="sol",
            assignee="worker-sol",
            fallback_models=["terra", "sonnet"],
            rate_limit_backoff_seconds=0,
        )
        self.assertEqual(result["status"], "completed")
        self.assertFalse(fell_to_terra.exists())
        self.assertTrue(fell_to_sonnet.exists())
        fallback_events = [
            c
            for c in list_changes(self.data, project_id="sample")["changes"]
            if c["event"] == "dispatch.fallback"
        ]
        self.assertEqual(
            (fallback_events[-1]["from_model"], fallback_events[-1]["to_model"]),
            ("sol", "sonnet"),
        )

    def test_per_model_autoresume_emits_single_reason_event_without_account(self):
        origin = current("custom")
        t0 = datetime(2026, 11, 28, 10, 0, 0, tzinfo=UTC)
        reset_at = datetime(2026, 11, 28, 11, 0, 0, tzinfo=UTC)
        after_reset = datetime(2026, 11, 28, 11, 0, 5, tzinfo=UTC)

        record_health(
            self.data,
            "sample",
            origin,
            "sol",
            {
                "failure_class": "quota-exhausted",
                "available_at": reset_at.isoformat(),
                "reason": "usage limit reached until 11:00Z",
            },
            task_id="card-1",
            attempt_id="job-0000000000000001",
            now=t0,
        )
        with self.assertRaisesRegex(ValueError, "usage limit reached until 11:00Z"):
            require_available(self.data, "sample", origin, "sol", now=t0)
        self.assertEqual(self.resumed_events(), [])

        require_available(self.data, "sample", origin, "sol", now=after_reset)
        require_available(self.data, "sample", origin, "sol", now=after_reset)
        events = self.resumed_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["model"], "sol")
        self.assertEqual(events[0]["task_id"], "card-1")
        self.assertEqual(events[0]["attempt_id"], "job-0000000000000001")
        self.assertIn("usage limit reached until 11:00Z", events[0]["reason"])


if __name__ == "__main__":
    unittest.main()
