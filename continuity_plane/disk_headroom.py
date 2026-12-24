"""Read-only filesystem headroom checks for new worker activity."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re

from .collaboration_registry import _atomic_write, _locked, default_data_root

GIB = 1024**3
MIB = 1024**2
CONFIG_NAME = "disk-headroom.json"
STATE_NAME = "disk-headroom-state.json"
REFUSE_GIB = 10
WARN_GIB = 30
_FSID_RE = re.compile(r"[0-9a-fA-F-]{36}")


class DiskHeadroomRefused(ValueError):
    """New worker activity refused by the disk headroom gate."""

    def __init__(self, status):
        super().__init__(f"{status['message']}; worker dispatch/resume refused (failed_gate: disk_headroom)")
        self.details = {"failed_gate": "disk_headroom", "disk_headroom": status}


def work_path(data_root=None):
    """The path measured for worker activity: <data-root>/work, or the data root itself."""
    root = Path(data_root or default_data_root())
    work = root / "work"
    return work if work.exists() else root


def retry_gate(data_root=None, project_id=None):
    """A supervisor resource gate: returns the refusal message, or None to allow a new attempt."""

    def gate():
        status = current(work_path(data_root), data_root)
        if project_id:
            observe(data_root, project_id, status)
        return status["message"] if status["state"] == "refuse" else None

    return gate


def require(path, data_root=None, project_id=None):
    """Measure, record the episode, and raise DiskHeadroomRefused when below the refuse line."""
    status = current(path, data_root)
    if project_id:
        observe(data_root, project_id, status)
    if status["state"] == "refuse":
        raise DiskHeadroomRefused(status)
    return status


def _mount(path: Path, mountinfo: str) -> tuple[str, str, str]:
    target = path.resolve()
    selected = None
    for line in mountinfo.splitlines():
        before, separator, after = line.partition(" - ")
        left, right = before.split(), after.split()
        if not separator or len(left) < 5 or len(right) < 2:
            continue
        mountpoint = Path(
            left[4].replace("\\040", " ").replace("\\011", "\t")
            .replace("\\012", "\n").replace("\\134", "\\")
        )
        if target.is_relative_to(mountpoint) and (
            selected is None or len(str(mountpoint)) > len(selected[0])
        ):
            selected = (str(mountpoint), right[0], left[2], right[1])
    if selected is None:
        raise OSError("mount information unavailable")
    return selected[1], selected[3], selected[2]


def _fsid_for(source: str, device_id: str, sysfs_root: Path) -> Path:
    if source.startswith("UUID="):
        candidate = sysfs_root / source[5:]
        if candidate.is_dir():
            return candidate
    candidates = [path for path in sysfs_root.iterdir() if _FSID_RE.fullmatch(path.name)]
    if source.startswith("/dev/"):
        try:
            device = os.stat(source)
            expected = f"{os.major(device.st_rdev)}:{os.minor(device.st_rdev)}"
            candidates = [
                fs
                for fs in candidates
                if any(
                    (item / "dev").read_text(encoding="ascii").strip() == expected
                    for item in (fs / "devices").iterdir()
                    if (item / "dev").is_file()
                )
            ]
        except OSError:
            candidates = []
    elif device_id and ":" in device_id:
        candidates = [
            fs
            for fs in candidates
            if any(
                (item / "dev").read_text(encoding="ascii").strip() == device_id
                for item in (fs / "devices").iterdir()
                if (item / "dev").is_file()
            )
        ]
    if len(candidates) != 1:
        raise OSError("btrfs filesystem could not be identified in sysfs")
    return candidates[0]


def measure(path, *, sysfs_root="/sys/fs/btrfs", mountinfo_path="/proc/self/mountinfo"):
    """Measure one mounted filesystem; injectable sysfs and mountinfo for tests."""
    location = Path(path)
    try:
        mountinfo = Path(mountinfo_path).read_text(encoding="utf-8")
        filesystem, source, device_id = _mount(location, mountinfo)
    except OSError as exc:
        try:
            stats = os.statvfs(location)
            return {
                "filesystem": "unknown",
                "free_bytes": stats.f_bavail * stats.f_frsize,
                "source": "statvfs",
                "mountinfo_error": str(exc),
            }
        except OSError:
            return {"filesystem": "unknown", "source": "mountinfo", "error": str(exc)}
    if filesystem != "btrfs":
        try:
            stats = os.statvfs(location)
            return {
                "filesystem": filesystem,
                "free_bytes": stats.f_bavail * stats.f_frsize,
                "source": "statvfs",
            }
        except OSError as exc:
            return {"filesystem": filesystem, "source": "statvfs", "error": str(exc)}
    try:
        fsid = _fsid_for(source, device_id, Path(sysfs_root))
        devices = list((fsid / "devices").glob("*/size"))
        if not devices:
            raise OSError("btrfs devices are unavailable in sysfs")
        device_bytes = sum(int(item.read_text(encoding="ascii")) * 512 for item in devices)
        allocation = fsid / "allocation"
        allocated = sum(
            int((allocation / kind / "disk_total").read_text(encoding="ascii"))
            for kind in ("data", "metadata", "system")
        )
        metadata = allocation / "metadata"
        metadata_free = int((metadata / "total_bytes").read_text(encoding="ascii")) - int(
            (metadata / "bytes_used").read_text(encoding="ascii")
        )
        try:
            stats = os.statvfs(location)
            free_bytes = stats.f_bavail * stats.f_frsize
        except OSError:
            free_bytes = None
        return {
            "filesystem": "btrfs",
            "unallocated_bytes": device_bytes - allocated,
            "metadata_free_bytes": metadata_free,
            "free_bytes": free_bytes,
            "source": str(fsid),
        }
    except (OSError, ValueError) as exc:
        return {"filesystem": "btrfs", "source": "sysfs", "error": str(exc)}


def thresholds(data_root=None):
    root = Path(data_root or default_data_root())
    config = {}
    try:
        value = json.loads((root / CONFIG_NAME).read_text(encoding="utf-8"))
        if isinstance(value, dict):
            config = value
    except (OSError, ValueError):
        pass
    result = {"refuse_gib": REFUSE_GIB, "warn_gib": WARN_GIB}
    for key, env_key in (
        ("refuse_gib", "CONTINUITY_DISK_REFUSE_GIB"),
        ("warn_gib", "CONTINUITY_DISK_WARN_GIB"),
    ):
        raw = os.environ.get(env_key, config.get(key, result[key]))
        try:
            parsed = float(raw)
            if parsed >= 0 and parsed < 1e9:
                result[key] = parsed
        except (TypeError, ValueError):
            pass
    return result


def assess(measurement, data_root=None):
    limits = thresholds(data_root)
    result = {**measurement, **limits}
    if measurement.get("filesystem") == "btrfs" and "unallocated_bytes" in measurement:
        unallocated = measurement["unallocated_bytes"] / GIB
        metadata = measurement["metadata_free_bytes"] / MIB
        result.update(unallocated_gib=unallocated, metadata_free_mib=metadata)
        free_gib = (
            measurement["free_bytes"] / GIB
            if isinstance(measurement.get("free_bytes"), int)
            else None
        )
        if unallocated < limits["refuse_gib"] or metadata + unallocated * 512 < 3072:
            state = "refuse"
        elif unallocated < limits["warn_gib"] or (metadata < 2048 and unallocated < 30):
            state = "warn"
        else:
            state = "ok"
        result["message"] = (
            f"disk headroom: free {free_gib:.1f} GiB, "
            if free_gib is not None
            else "disk headroom: free n/a, "
        ) + (
            f"metadata free {metadata:.0f} MiB, unallocated {unallocated:.1f} GiB "
            f"(state={state})"
        )
    elif measurement.get("filesystem") != "btrfs" and "free_bytes" in measurement:
        free = measurement["free_bytes"] / GIB
        result.update(free_gib=free)
        state = "refuse" if free < limits["refuse_gib"] else "warn" if free < limits["warn_gib"] else "ok"
        result["message"] = (
            f"disk headroom: free {free:.1f} GiB, metadata free n/a, "
            f"unallocated n/a (state={state})"
        )
    else:
        state = "unknown"
        result["message"] = f"disk headroom unknown: {measurement.get('error', 'measurement unavailable')}"
    result["state"] = state
    result["failed_gate"] = "disk_headroom" if state == "refuse" else None
    return result


def current(path, data_root=None):
    location = Path(path)
    if not location.exists():
        location = location.parent
    return assess(measure(location), data_root)


def observe(data_root, project_id, status):
    """Notify the active controller once per low-headroom episode, and again on escalation to refuse.

    The state file is written only when the recorded state changes, so frequent
    status reads (panel refresh, dispatch-health) do not write to the disk.
    """
    from .controller_lease import active_owner
    from .collaboration_inbox import send_message

    state = status.get("state")
    if state not in {"ok", "warn", "refuse"}:
        return False
    path = Path(data_root or default_data_root()) / STATE_NAME
    current_doc = _load_state(path).get(project_id) or {}
    if state == "ok":
        if not current_doc.get("active"):
            return False
    elif current_doc.get("active") and current_doc.get("notified") and (
        current_doc.get("state") == state or current_doc.get("state") == "refuse"
    ):
        return False
    with _locked(path):
        document = _load_state(path)
        before = dict(document.get(project_id) or {})
        previous = dict(before)
        if state == "ok":
            if not previous.get("active"):
                return False
            document[project_id] = {"active": False, "state": "ok"}
            _atomic_write(path, document)
            return False
        if not previous.get("active"):
            previous = {"active": True, "state": state, "notified": False}
        elif state == "refuse" and previous.get("state") != "refuse":
            previous = {"active": True, "state": "refuse", "notified": False}
        elif previous.get("notified"):
            return False
        document[project_id] = previous
        recipient = active_owner(data_root, project_id)
        sent = False
        if recipient:
            try:
                send_message(
                    data_root,
                    project_id=project_id,
                    sender="continuity-disk-guard",
                    recipient=recipient,
                    body=status["message"],
                )
            except (OSError, ValueError):
                pass
            else:
                previous["notified"] = True
                sent = True
        if previous != before:
            _atomic_write(path, document)
        return sent


def _load_state(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}
