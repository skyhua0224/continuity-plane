"""Prefer persistent work roots; temporary buffers must not become recovery state."""

import json
import os
import re
import shutil
import socket
import sys
import time
from pathlib import Path


def describe(path, *, mountinfo=None):
    path = Path(path).expanduser().resolve()
    fs_type = "unknown"
    mount = None
    if mountinfo is None and sys.platform.startswith("linux"):
        try:
            mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
        except OSError:
            pass
    if isinstance(mountinfo, str):
        for line in mountinfo.splitlines():
            before, separator, after = line.partition(" - ")
            fields = before.split()
            filesystem_fields = after.split()
            if not separator or len(fields) < 5 or not filesystem_fields:
                continue
            # mountinfo escapes whitespace and literal backslashes in mount paths.
            place = Path(
                fields[4]
                .replace("\\040", " ")
                .replace("\\011", "\t")
                .replace("\\012", "\n")
                .replace("\\134", "\\")
            )
            if path.is_relative_to(place) and (
                mount is None or len(str(place)) > len(str(mount))
            ):
                mount, fs_type = place, filesystem_fields[0]
    temporary_location = any(
        path.is_relative_to(Path(p).resolve())
        for p in (
            "/tmp",
            "/var/tmp",
            "/dev/shm",
            "/private/tmp",
            "/private/var/tmp",
            "/private/var/folders",
        )
    )
    if os.name == "nt":
        temporary_location = any(
            path.is_relative_to(Path(os.environ[k]).resolve())
            for k in ("TEMP", "TMP")
            if os.environ.get(k)
        )
    volatile = fs_type in {"tmpfs", "ramfs"} or temporary_location
    unverified = sys.platform.startswith("linux") and fs_type == "unknown"
    return {
        "path": str(path),
        "filesystem": fs_type,
        "memory_backed": fs_type in {"tmpfs", "ramfs"},
        "temporary_location": temporary_location,
        "recovery_suitable": not volatile and not unverified,
        "warning": "Do not retain task bodies, reports, threads or checkpoints here; choose a persistent workspace"
        if volatile
        else "Filesystem could not be verified; do not assume this is persistent storage"
        if unverified
        else None,
        "durability": "location/filesystem observation, not a backup or power-loss guarantee",
    }


def workspace(data_root=None):
    explicit = os.environ.get("CONTINUITY_WORK_ROOT")
    base = (
        Path(explicit).expanduser()
        if explicit
        else Path(data_root) / "work"
        if data_root
        else Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        / "continuity/work"
    )
    requested = base
    rejected = []
    # A user home may itself be memory-backed. Never label the fallback durable
    # without checking it as well, and never silently create recovery state there.
    for candidate in dict.fromkeys(
        (base, Path.home() / ".local/state/continuity/work")
    ):
        observation = describe(candidate)
        if not observation["recovery_suitable"]:
            rejected.append({**observation, "reason": "volatile-location"})
            continue
        try:
            candidate.mkdir(parents=True, exist_ok=True)
        except OSError:
            rejected.append({**observation, "reason": "unwritable-location"})
            continue
        # Resolve again after creation (including previously missing symlinks).
        observation = describe(candidate)
        if not observation["recovery_suitable"]:
            rejected.append({**observation, "reason": "volatile-location"})
            continue
        if rejected:
            observation["fallback_from"] = str(requested)
            observation["rejected_locations"] = rejected
        return candidate.resolve(), observation
    return None, {
        "path": None,
        "recovery_suitable": False,
        "rejected_locations": rejected,
        "warning": "Persistent scratch unavailable; ordinary command may continue but recovery artifacts cannot be guaranteed",
    }


def sync_directory(path):
    if os.name != "posix":
        return False
    try:
        fd = os.open(str(Path(path)), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def command(args):
    import json

    path = Path(args.path).expanduser()
    if not path.is_absolute():
        path = Path(args.root).expanduser().resolve() / path
    print(json.dumps(describe(path), ensure_ascii=False, sort_keys=True))
    return 0


def register_cli(commands):
    parser = commands.add_parser(
        "storage",
        help="Inspect persistence of task/artifact locations; no account or State access",
    )
    group = parser.add_subparsers(dest="storage_action", required=True)
    inspect = group.add_parser(
        "inspect",
        help="Detect temporary locations and Linux tmpfs/ramfs even outside /tmp",
    )
    inspect.add_argument("--path", required=True)
    inspect.add_argument("--root", default=".")
    inspect.set_defaults(handler=command)
    from .storage_lifecycle import register_subcommands

    register_subcommands(group)


# ---------------------------------------------------------------- job temp files

TEMP_KEEP_SECONDS = 7 * 86400
_OWNER = ".continuity-job.json"


def _temp_folder(work_root, job_id):
    name = re.sub(r"[^0-9A-Za-z]", "", str(job_id or "").removeprefix("job-"))[:12]
    return Path(work_root) / "t" / name if work_root and name else None


def job_temp(work_root, job_id, *, project_id=None):
    """The job's own temp directory below the work root, or None.

    Jobs used to share the work root as TMPDIR, so whatever their tests left
    behind stayed there for good. The name is short because tests put Unix
    sockets, whose path is limited to about 100 bytes, into TMPDIR.
    """
    from .supervisor import _process_identity

    folder = _temp_folder(work_root, job_id)
    if folder is None:
        return None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / _OWNER).write_text(
            json.dumps(
                {
                    "job_id": job_id,
                    "project_id": project_id,
                    "pid": os.getpid(),
                    "identity": _process_identity(os.getpid()),
                    "host": socket.gethostname(),
                }
            ),
            encoding="utf-8",
        )
    except OSError:
        return None
    return folder


def _linked_worktree(folder):
    """True when a Git worktree of a repository outside `folder` lives in it."""
    for current, directories, files in os.walk(folder):
        path = Path(current)
        if ".git" in directories:
            directories.remove(".git")
        if ".git" in files:
            try:
                target = (path / ".git").read_text(encoding="utf-8").partition("gitdir:")[2]
            except (OSError, UnicodeError):
                return True
            target = path / target.strip()
            if target.exists() and not target.resolve().is_relative_to(folder.resolve()):
                return True
    return False


def sweep_job_temp(work_root, *, now=None, keep_seconds=TEMP_KEEP_SECONDS, budget_seconds=20):
    """Remove temp directories of jobs that ended more than `keep_seconds` ago.

    Only directories that `job_temp` made are considered, and only when the
    recorded supervisor is gone. Returns the removed names. Never raises.
    """
    from .supervisor import process_state

    removed = []
    deadline = time.monotonic() + budget_seconds
    now = time.time() if now is None else now
    try:
        folders = sorted((Path(work_root) / "t").iterdir())
    except OSError:
        return removed
    for folder in folders:
        if time.monotonic() > deadline:
            break
        try:
            if folder.is_symlink() or not folder.is_dir():
                continue
            marker = folder / _OWNER
            owner = json.loads(marker.read_text(encoding="utf-8"))
            newest = max(marker.stat().st_mtime, folder.stat().st_mtime)
            if (
                now - newest < keep_seconds
                or process_state(owner.get("pid"), owner.get("identity"), owner.get("host"))
                != "gone"
                or _linked_worktree(folder)
            ):
                continue
            shutil.rmtree(folder, ignore_errors=True)
            if not folder.exists():
                removed.append(folder.name)
        except (OSError, ValueError, AttributeError):
            continue
    return removed


def end_job_temp(data_root, job_id):
    """Start the keep time of an ended job's temp files and sweep older ones."""
    work_root, _ = workspace(data_root)
    folder = _temp_folder(work_root, job_id)
    if folder is None:
        return []
    try:
        os.utime(folder / _OWNER)
    except OSError:
        pass
    return sweep_job_temp(work_root)
