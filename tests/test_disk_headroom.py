from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from continuity_plane import disk_headroom


class DiskHeadroomTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        # Test the shipped limits, not the override the tests package installs.
        os.environ.pop("CONTINUITY_DISK_REFUSE_GIB", None)
        os.environ.pop("CONTINUITY_DISK_WARN_GIB", None)
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.sysfs = self.root / "sys/fs/btrfs"
        self.fsid = self.sysfs / "11111111-2222-3333-4444-555555555555"
        (self.fsid / "devices/dev1").mkdir(parents=True)
        (self.fsid / "devices/dev1/size").write_text(str(100 * disk_headroom.GIB // 512))
        (self.fsid / "devices/dev1/dev").write_text("8:1")
        for kind, used in (("data", 40), ("metadata", 20), ("system", 1)):
            allocation = self.fsid / "allocation" / kind
            allocation.mkdir(parents=True)
            (allocation / "disk_total").write_text(str(used * disk_headroom.GIB))
        metadata = self.fsid / "allocation/metadata"
        (metadata / "total_bytes").write_text(str(22 * disk_headroom.GIB))
        (metadata / "bytes_used").write_text(str(20 * disk_headroom.GIB))
        self.mountinfo = self.root / "mountinfo"
        self.mountinfo.write_text(
            "36 25 8:1 / /mnt rw,relatime - btrfs "
            "UUID=11111111-2222-3333-4444-555555555555 rw,ssd,space_cache=v2\n"
        )

    def tearDown(self):
        self.temporary.cleanup()

    def measure(self):
        return disk_headroom.measure(
            "/mnt/work",
            sysfs_root=self.sysfs,
            mountinfo_path=self.mountinfo,
        )

    def test_measurement_uses_device_size_and_allocation_totals(self):
        measured = self.measure()
        self.assertEqual(measured["filesystem"], "btrfs")
        self.assertEqual(measured["unallocated_bytes"], 39 * disk_headroom.GIB)
        self.assertEqual(measured["metadata_free_bytes"], 2 * disk_headroom.GIB)

    def test_ok_warn_refuse_and_metadata_tight(self):
        self.assertEqual(disk_headroom.assess(self.measure())["state"], "ok")
        measured = self.measure()
        measured["unallocated_bytes"] = 20 * disk_headroom.GIB
        self.assertEqual(disk_headroom.assess(measured)["state"], "warn")
        measured["unallocated_bytes"] = 9 * disk_headroom.GIB
        self.assertEqual(disk_headroom.assess(measured)["state"], "refuse")
        measured["metadata_free_bytes"] = 1024 * disk_headroom.MIB
        measured["unallocated_bytes"] = 5 * disk_headroom.GIB
        self.assertEqual(disk_headroom.assess(measured)["state"], "refuse")

    def test_missing_sysfs_is_unknown(self):
        result = disk_headroom.assess(
            disk_headroom.measure(
                "/mnt/work",
                sysfs_root=self.root / "missing",
                mountinfo_path=self.mountinfo,
            )
        )
        self.assertEqual(result["state"], "unknown")
        self.assertIsNone(result["failed_gate"])

    def test_non_btrfs_uses_statvfs(self):
        mount = self.root / "ext4.mountinfo"
        mount.write_text("36 25 8:1 / /mnt rw - ext4 /dev/fake rw\n")
        with patch("continuity_plane.disk_headroom.os.statvfs") as statvfs:
            statvfs.return_value.f_bavail = 8
            statvfs.return_value.f_frsize = disk_headroom.GIB
            result = disk_headroom.assess(
                disk_headroom.measure(
                    "/mnt/work", sysfs_root=self.sysfs, mountinfo_path=mount
                )
            )
        self.assertEqual(result["source"], "statvfs")
        self.assertEqual(result["state"], "refuse")

    def test_notice_is_once_until_recovery(self):
        warning = {"state": "warn", "message": "disk warning"}
        with patch("continuity_plane.controller_lease.active_owner", return_value="owner"), patch(
            "continuity_plane.collaboration_inbox.send_message"
        ) as send:
            self.assertTrue(disk_headroom.observe(self.root, "demo", warning))
            self.assertFalse(disk_headroom.observe(self.root, "demo", warning))
            disk_headroom.observe(self.root, "demo", {"state": "ok"})
            self.assertTrue(disk_headroom.observe(self.root, "demo", warning))
        self.assertEqual(send.call_count, 2)

    def test_multiple_devices_are_summed(self):
        (self.fsid / "devices/dev2").mkdir()
        (self.fsid / "devices/dev2/size").write_text(str(50 * disk_headroom.GIB // 512))
        self.assertEqual(self.measure()["unallocated_bytes"], 89 * disk_headroom.GIB)

    def test_escalation_to_refuse_notifies_again(self):
        with patch("continuity_plane.controller_lease.active_owner", return_value="owner"), patch(
            "continuity_plane.collaboration_inbox.send_message"
        ) as send:
            self.assertTrue(disk_headroom.observe(self.root, "demo", {"state": "warn", "message": "w"}))
            self.assertTrue(disk_headroom.observe(self.root, "demo", {"state": "refuse", "message": "r"}))
            self.assertFalse(disk_headroom.observe(self.root, "demo", {"state": "refuse", "message": "r"}))
            self.assertFalse(disk_headroom.observe(self.root, "demo", {"state": "warn", "message": "w"}))
        self.assertEqual(send.call_count, 2)

    def test_repeated_reads_do_not_write_state(self):
        with patch("continuity_plane.controller_lease.active_owner", return_value=None), patch(
            "continuity_plane.collaboration_inbox.send_message"
        ), patch("continuity_plane.disk_headroom._atomic_write", wraps=disk_headroom._atomic_write) as write:
            for _ in range(5):
                disk_headroom.observe(self.root, "demo", {"state": "ok", "message": "ok"})
            self.assertEqual(write.call_count, 0)
            for _ in range(5):
                disk_headroom.observe(self.root, "demo", {"state": "warn", "message": "w"})
            self.assertEqual(write.call_count, 1)

    def test_refusal_carries_disk_headroom_gate_for_the_cli(self):
        status = {"state": "refuse", "message": "disk headroom: low"}
        with patch("continuity_plane.disk_headroom.current", return_value=status), patch(
            "continuity_plane.disk_headroom.observe", return_value=False
        ):
            with self.assertRaises(disk_headroom.DiskHeadroomRefused) as caught:
                disk_headroom.require(self.root, self.root, "demo")
        self.assertIsInstance(caught.exception, ValueError)
        self.assertEqual(caught.exception.details["failed_gate"], "disk_headroom")

    def test_cli_run_commands_refuse_before_starting(self):
        from continuity_plane import cli

        marker = self.root / "started"
        status = {"state": "refuse", "message": "disk headroom: low"}
        for group in ("supervisor", "collaboration"):
            with self.subTest(group=group), patch(
                "continuity_plane.disk_headroom.current", return_value=status
            ), patch("continuity_plane.disk_headroom.observe", return_value=False), patch(
                "continuity_plane.supervisor.run_attempt"
            ) as run:
                with self.assertRaises(disk_headroom.DiskHeadroomRefused):
                    cli.main([
                        group, "run", "--data-root", str(self.root), "--project-id", "demo",
                        "--task-id", "t", "--assignee", "w", "--", "touch", str(marker),
                    ])
                run.assert_not_called()
        self.assertFalse(marker.exists())

    def test_retry_gate_reports_refusal_only(self):
        with patch("continuity_plane.disk_headroom.observe", return_value=False), patch(
            "continuity_plane.disk_headroom.current",
            side_effect=[{"state": "warn", "message": "w"}, {"state": "refuse", "message": "r"}],
        ):
            gate = disk_headroom.retry_gate(self.root, "demo")
            self.assertIsNone(gate())
            self.assertEqual(gate(), "r")

    def test_dispatch_gate_refuses_before_touching_running_jobs(self):
        from continuity_plane import worker_dispatch

        data = self.root / "data"
        data.mkdir()
        with patch("continuity_plane.worker_dispatch.list_projects", return_value=[]), patch(
            "continuity_plane.disk_headroom.current",
            return_value={
                "state": "refuse",
                "failed_gate": "disk_headroom",
                "message": "disk headroom: 5.0 GiB unallocated, 1024 MiB metadata free",
            },
        ), patch("continuity_plane.disk_headroom.observe", return_value=False):
            with self.assertRaisesRegex(ValueError, "failed_gate: disk_headroom"):
                worker_dispatch.dispatch(
                    self.root,
                    data_root=data,
                    project_id="demo",
                    task_id="not-read",
                )
        self.assertFalse((data / "projects/demo/worker-jobs.json").exists())

    def test_dispatch_health_includes_headroom(self):
        from continuity_plane.dispatch_health import show

        status = {
            "filesystem": "btrfs",
            "state": "warn",
            "free_gib": 40,
            "metadata_free_mib": 1000,
            "unallocated_gib": 20,
        }
        with patch("continuity_plane.disk_headroom.current", return_value=status), patch(
            "continuity_plane.disk_headroom.observe", return_value=False
        ):
            result = show(self.root, "demo")
        self.assertEqual(result["disk_headroom"], status)


if __name__ == "__main__":
    unittest.main()
