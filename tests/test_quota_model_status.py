"""Quota report: per-model running jobs, last provider-limit error and unknown quota."""

import contextlib
import io
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from continuity_plane.cli import main
from continuity_plane.collaboration_registry import project_data_dir, register_project
from continuity_plane.dispatch_health import record as record_health
from continuity_plane.planning_api import handle_tool
from continuity_plane.runtime_origin import current
from continuity_plane.subscription_quota import (
    _account_readings,
    format_report,
    record,
    report,
)
from continuity_plane import owner_panel
from unittest import mock


class QuotaModelStatusTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        self.data = base / "data"
        self.root = base / "repo"
        self.root.mkdir()
        register_project(self.data, project_id="sample", control_root=self.root)
        adapters = {
            "glm-wrapper": {"provider": "codex", "model": "glm-x"},
            "sol": {"provider": "codex", "official_subscription": True},
            "keyed": {"provider": "claude"},
            "idle": {"provider": "codex"},
        }
        (self.data / "executor-adapters.json").write_text(json.dumps(adapters), encoding="utf-8")
        self.project = project_data_dir(self.data, "sample")
        self.reset = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        record_health(
            self.data,
            "sample",
            current("codex"),
            "glm-wrapper",
            {
                "failure_class": "rate-limit",
                "available_at": self.reset,
                "provider_message": "429 Too Many Requests\nquota for this key is used up",
            },
            task_id="card-a",
            attempt_id="job-a",
        )
        record(
            self.data,
            "sample",
            "sol",
            used_percent=40,
            resets_at=self.reset,
            source="test-only:native",
            official_subscription=True,
        )
        history = {
            "job-run": {"job_id": "job-run", "task_id": "card-b", "model": "glm-wrapper", "status": "running", "job_status": "running"},
            "job-auth": {
                "job_id": "job-auth",
                "task_id": "card-c",
                "model": "keyed",
                "status": "failed",
                "job_status": "failed",
                "failure_class": "authentication",
                "reason": "worker failed",
                "finished_at": "2026-01-02T03:04:05+00:00",
            },
            "job-old": {
                "job_id": "job-old",
                "task_id": "card-d",
                "model": "keyed",
                "status": "failed",
                "job_status": "failed",
                "failure_class": "capacity",
                "reason": "overloaded",
                "finished_at": "2026-01-01T00:00:00+00:00",
            },
            "job-ok": {"job_id": "job-ok", "task_id": "card-e", "model": "idle", "status": "failed", "job_status": "failed", "failure_class": "permanent"},
        }
        (self.project / "worker-job-history.json").write_text(json.dumps(history), encoding="utf-8")
        result = self.project / "worker-jobs" / "job-auth" / "result.json"
        result.parent.mkdir(parents=True)
        result.write_text(
            json.dumps({"failure_class": "authentication", "provider_message": "401 invalid API key\n  please log in"}),
            encoding="utf-8",
        )

    def rows(self):
        return {row["model"]: row for row in report(self.data, "sample", details=True)["model_status"]}

    def test_wrapper_model_shows_last_error_and_unknown_quota(self):
        row = self.rows()["glm-wrapper"]
        self.assertEqual(row["running_jobs"], 1)
        self.assertIsNone(row["counters"])
        self.assertTrue(row["remaining_quota"].startswith("unknown"))
        self.assertIn("only signal", row["remaining_quota"])
        error = row["last_error"]
        self.assertEqual(error["class"], "rate-limit")
        self.assertEqual(error["available_at"], self.reset)
        self.assertEqual(error["excerpt"], "429 Too Many Requests quota for this key is used up")
        self.assertEqual(error["source"], "dispatch-health")

    def test_counters_job_result_errors_and_quiet_models(self):
        rows = self.rows()
        self.assertEqual(rows["sol"]["counters"]["used_percent"], 40)
        self.assertTrue(rows["sol"]["remaining_quota"].startswith("recorded: 60% left"))
        self.assertIsNone(rows["sol"]["last_error"])
        keyed = rows["keyed"]["last_error"]
        self.assertEqual((keyed["class"], keyed["source"]), ("authentication", "job-result"))
        self.assertEqual(keyed["excerpt"], "401 invalid API key please log in")
        self.assertIsNone(keyed["available_at"])
        self.assertIsNone(rows["idle"]["last_error"])
        self.assertIn("no provider-limit error", rows["idle"]["remaining_quota"])
        self.assertNotIn("model_status", report(self.data, "sample"))

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["quota", "report", "--data-root", str(self.data), "--project-id", "sample", *args])
        self.assertEqual(code, 0)
        return output.getvalue()

    def test_cli_text_json_and_mcp_carry_the_model_status(self):
        text = self.cli("--format", "text")
        line = next(item for item in text.splitlines() if item.startswith("glm-wrapper:"))
        self.assertIn("running=1", line)
        self.assertIn("quota unknown", line)
        self.assertIn("rate-limit available_at=" + self.reset, line)
        self.assertIn("... 2 more rows; use --format json", text)
        value = json.loads(self.cli())
        self.assertEqual(value["models"]["sol"]["used_percent"], 40)
        self.assertEqual(len(value["model_status"]), 4)
        call = {"action": "quota.report", "project_id": "sample", "root": str(self.root), "data_root": str(self.data), "parameters": {}}
        mcp = handle_tool("continuity_plan", {**call, "format": "json"})
        models = {row["model"] for row in json.loads(mcp["content"][0]["text"])["model_status"]}
        self.assertEqual(models, {"glm-wrapper", "sol", "keyed", "idle"})
        brief = handle_tool("continuity_plan", call)["content"][0]["text"]
        self.assertEqual(brief.splitlines(), text.splitlines())
        self.assertNotIn("output truncated", brief)

    def test_text_report_cuts_whole_rows_to_budget(self):
        value = report(self.data, "sample", details=True)
        text = format_report(value, max_output_bytes=250)
        self.assertLessEqual(len(text.encode()), 250)
        self.assertIn("more rows; use --format json", text)
        self.assertFalse(text.splitlines()[0].endswith(";"))

    def test_text_report_without_omitted_rows_fits_budget(self):
        value = {
            "coverage": "coverage",
            "model_status": [],
            "account_readings": [],
            "handoffs": [],
            "account_pacing": [],
        }
        text = format_report(value, max_output_bytes=64)
        self.assertLessEqual(len(text.encode()), 64)
        self.assertNotIn("more rows", text)

    def test_expired_counter_never_reports_zero_remaining(self):
        now = datetime(2026, 12, 18, tzinfo=UTC)
        past_reset = (now - timedelta(days=1)).isoformat()
        record(
            self.data,
            "sample",
            "expired-model",
            used_percent=100,
            resets_at=(now + timedelta(hours=1)).isoformat(),
            source="test-only:native",
            official_subscription=True,
            now=now - timedelta(days=2),
        )
        path = self.project / "subscription-quota.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        entry = next(
            item for item in value["models"].values()
            if item["model"] == "expired-model"
        )
        entry["resets_at"] = past_reset
        path.write_text(json.dumps(value), encoding="utf-8")
        row = next(
            row for row in report(self.data, "sample", now=now, details=True)["model_status"]
            if row["model"] == "expired-model"
        )
        self.assertIn("last reading expired at reset", row["remaining_quota"])
        self.assertNotIn("0% left", row["remaining_quota"])

    def test_cached_account_quota_and_model_label_are_reported_without_refresh(self):
        now = datetime.now(UTC)
        observed = now - timedelta(minutes=10)
        reading = {
            "label": "Configured Claude account",
            "windows": [
                {
                    "name": "weekly",
                    "used_percent": 63.5,
                    "resets_at": (now + timedelta(days=2)).isoformat(),
                    "observed_at": observed.isoformat(),
                }
            ],
            "reason": None,
        }
        (self.data / owner_panel.SETTINGS_NAME).write_text(
            json.dumps(
                {
                    "quota_labels": {"cc2sonnet": "Configured Claude account"},
                    "quota_sources": [{"label": "Configured Claude account", "file": "unused"}],
                }
            ),
            encoding="utf-8",
        )
        (self.data / owner_panel.CACHE_NAME).write_text(
            json.dumps(
                {
                    "quota_read_at": now.isoformat(),
                    "quota_readings": [reading],
                    "quota_recorded": [],
                    "quota_labels": {"cc2sonnet": "Configured Claude account"},
                }
            ),
            encoding="utf-8",
        )
        adapter_path = self.data / "executor-adapters.json"
        adapters = json.loads(adapter_path.read_text(encoding="utf-8"))
        adapters["cc2sonnet"] = {"provider": "claude"}
        adapter_path.write_text(json.dumps(adapters), encoding="utf-8")
        history_path = self.project / "worker-job-history.json"
        history = json.loads(history_path.read_text(encoding="utf-8"))
        history["job-cc2sonnet"] = {
            "job_id": "job-cc2sonnet",
            "task_id": "card-cc2sonnet",
            "model": "cc2sonnet",
            "status": "running",
            "job_status": "running",
        }
        history_path.write_text(json.dumps(history), encoding="utf-8")
        with mock.patch.object(owner_panel, "_read_source") as read_source:
            payload = report(self.data, "sample", now=now, details=True)
        read_source.assert_not_called()
        account = payload["account_readings"][0]
        self.assertEqual(account["label"], reading["label"])
        self.assertEqual(account["windows"][0]["used_percent"], 63.5)
        self.assertEqual(account["windows"][0]["age_seconds"], 600)
        model = next(row for row in payload["model_status"] if row["model"] == "cc2sonnet")
        self.assertEqual(model["account_label"], reading["label"])
        self.assertEqual(model["remaining_quota"], f"account reading: see {reading['label']}")
        text = format_report(payload, now=now)
        self.assertLess(text.index("account Configured Claude account"), text.index("cc2sonnet"))
        self.assertIn("weekly used=63.5%", text)

    def test_stale_account_cache_uses_configured_source(self):
        now = datetime.now(UTC)
        (self.data / owner_panel.SETTINGS_NAME).write_text(
            json.dumps({"quota_sources": [{"label": "Account", "file": "configured"}]}),
            encoding="utf-8",
        )
        (self.data / owner_panel.CACHE_NAME).write_text(
            json.dumps({"quota_read_at": (now - timedelta(minutes=31)).isoformat()}),
            encoding="utf-8",
        )
        source_reading = {
            "label": "Account",
            "windows": [
                {
                    "name": "five-hour",
                    "used_percent": 20,
                    "resets_at": (now + timedelta(hours=2)).isoformat(),
                    "observed_at": now.isoformat(),
                }
            ],
        }
        with mock.patch.object(owner_panel, "_read_source", return_value=source_reading) as read_source:
            rows, _ = _account_readings(self.data, now)
        read_source.assert_called_once()
        self.assertEqual(rows[0]["label"], "Account")
        self.assertEqual(rows[0]["windows"][0]["used_percent"], 20)
        cached = json.loads((self.data / owner_panel.CACHE_NAME).read_text(encoding="utf-8"))
        self.assertEqual(cached["quota_readings"][0]["windows"][0]["used_percent"], 20)
        self.assertEqual(cached["quota_read_at"], now.isoformat())
        with mock.patch.object(owner_panel, "_read_source") as read_again:
            _account_readings(self.data, now + timedelta(minutes=1))
        read_again.assert_not_called()

    def test_settings_labels_override_cached_labels_and_missing_reading_is_truthful(self):
        now = datetime.now(UTC)
        (self.data / owner_panel.SETTINGS_NAME).write_text(
            json.dumps({"quota_labels": {"cc2sonnet": "Current account"}}),
            encoding="utf-8",
        )
        (self.data / owner_panel.CACHE_NAME).write_text(
            json.dumps(
                {
                    "quota_read_at": now.isoformat(),
                    "quota_readings": [],
                    "quota_labels": {"cc2sonnet": "Stale account"},
                }
            ),
            encoding="utf-8",
        )
        adapters = json.loads((self.data / "executor-adapters.json").read_text(encoding="utf-8"))
        adapters["cc2sonnet"] = {"provider": "claude"}
        (self.data / "executor-adapters.json").write_text(json.dumps(adapters), encoding="utf-8")
        payload = report(self.data, "sample", now=now, details=True)
        model = next(row for row in payload["model_status"] if row["model"] == "cc2sonnet")
        self.assertEqual(model["account_label"], "Current account")
        self.assertEqual(model["remaining_quota"], "no current reading for account Current account")


if __name__ == "__main__":
    unittest.main()
