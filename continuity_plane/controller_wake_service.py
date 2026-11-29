"""Login service for the controller wake relay.

Linux uses a systemd user unit, macOS a launchd agent and Windows the
per-user Run key, the same forms as `notify service install`. The relay
can run on the state host or, with a remote route, on the controller host
where the T3 session lives.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .controller_wake import DEFAULT_CONSUMER, WakeRelayError, _load_relay_state

SERVICE_NAME = "continuity-controller-wake-relay"
LAUNCHD_LABEL = "io.github.continuity-plane.controller-wake-relay"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "ContinuityControllerWakeRelay"
MAX_LOG_BYTES = 1024 * 1024


def relay_dir(data_root: Path | str | None) -> Path:
    from .collaboration_registry import default_data_root

    return Path(data_root) if data_root is not None else default_data_root()


def log_path(data_root: Path | str | None) -> Path:
    return relay_dir(data_root) / "controller-wake-relay" / "serve.log"


def _interpreter(background: bool) -> str:
    executable = Path(sys.executable)
    if background and os.name == "nt":
        windowless = executable.with_name("pythonw.exe")
        if windowless.exists():
            return str(windowless)
    return str(executable)


def serve_command(
    data_root: Path | str | None,
    *,
    project_id: str | None,
    all_projects: bool,
    consumer: str = DEFAULT_CONSUMER,
    poll_seconds: float = 1.0,
    max_events: int = 100,
    retry_delay_seconds: float = 1.0,
    max_retry_delay_seconds: float = 300.0,
    max_retry_attempts: int = 30,
    delivery_timeout_seconds: float = 30.0,
    remote: dict[str, Any] | None = None,
    background: bool = True,
    t3_executable: str | None = None,
    allow_command_targets: bool = False,
) -> list[str]:
    """The exact foreground command the login service runs.

    Login services do not inherit the shell environment, so the data root and
    log file are named explicitly; a background process has no usable stderr.
    """

    package = __package__ or "continuity_plane"
    root = relay_dir(data_root).resolve()
    command = [
        _interpreter(background),
        "-m",
        f"{package}.cli",
        "controller",
        "wake-relay",
        "--consumer",
        consumer,
        "--poll-seconds",
        str(poll_seconds),
        "--max-events",
        str(max_events),
        "--retry-delay-seconds",
        str(retry_delay_seconds),
        "--max-retry-delay-seconds",
        str(max_retry_delay_seconds),
        "--max-retry-attempts",
        str(max_retry_attempts),
        "--delivery-timeout-seconds",
        str(delivery_timeout_seconds),
    ]
    if t3_executable:
        command += ["--t3-executable", t3_executable]
    if allow_command_targets:
        command += ["--allow-command-targets"]
    if remote:
        if not project_id or all_projects:
            raise WakeRelayError(
                "a remote relay service needs --project-id; the --remote-root maps to "
                "one registered project"
            )
        command += ["--project-id", project_id, "--remote", remote["host"], "--remote-root", remote["root"]]
        if remote.get("data_root"):
            command += ["--remote-data-root", remote["data_root"]]
        command += [
            "--remote-endpoint",
            remote.get("endpoint") or "continuity-remote-cli",
            "--remote-timeout",
            str(float(remote.get("timeout") or 30)),
        ]
    elif project_id:
        command += ["--project-id", project_id]
    elif all_projects:
        command.append("--all-projects")
    else:
        raise WakeRelayError(
            "service install needs --project-id or --all-projects"
        )
    command += ["--data-root", str(root), "--log-file", str(log_path(root))]
    return command


@contextmanager
def single_instance(data_root: Path | str | None) -> Iterator[None]:
    """Hold a non-blocking lock so a second relay exits instead of competing."""

    path = relay_dir(data_root) / "controller-wake-relay" / "serve.lock"
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = path.open("a+", encoding="utf-8")
    try:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise WakeRelayError(
                "another controller wake relay is already running for this data root; "
                "check `continuity controller wake-relay service status` and stop it "
                "before starting another"
            ) from None
        yield
    finally:
        handle.close()  # closing releases either lock


def running(data_root: Path | str | None) -> bool:
    """True when some process currently holds the single-instance lock."""

    try:
        with single_instance(data_root):
            return False
    except WakeRelayError:
        return True


class LogFile:
    """Append bounded operational lines without recording wake message bodies."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)

    def __call__(self, line: str) -> None:
        from datetime import UTC, datetime

        try:
            if self.path.exists() and self.path.stat().st_size > MAX_LOG_BYTES:
                os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(
                    f"{datetime.now(UTC).isoformat(timespec='seconds')} {line}\n"
                )
        except OSError:
            pass


def _unit_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "systemd" / "user" / f"{SERVICE_NAME}.service"


def _systemd_word(word: str) -> str:
    if any(c.isspace() or c in "\"'\\;$%" for c in word):
        escaped = (
            word.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("%", "%%")
            .replace("$", "$$")
        )
        return f'"{escaped}"'
    return word


def systemd_unit(command: list[str]) -> str:
    return (
        "[Unit]\n"
        "Description=Continuity controller wake relay\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n\n"
        "[Service]\n"
        f"ExecStart={' '.join(_systemd_word(word) for word in command)}\n"
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def _run(*command: str) -> subprocess.CompletedProcess:
    return subprocess.run(list(command), capture_output=True, text=True, timeout=60)


def _windows_command_line(command: list[str]) -> str:
    return subprocess.list2cmdline(command)


def install(
    data_root: Path | str | None,
    *,
    project_id: str | None,
    all_projects: bool,
    consumer: str = DEFAULT_CONSUMER,
    poll_seconds: float = 1.0,
    max_events: int = 100,
    retry_delay_seconds: float = 1.0,
    max_retry_delay_seconds: float = 300.0,
    max_retry_attempts: int = 30,
    delivery_timeout_seconds: float = 30.0,
    remote: dict[str, Any] | None = None,
    start: bool = True,
    t3_executable: str | None = None,
    allow_command_targets: bool = False,
) -> dict[str, Any]:
    command = serve_command(
        data_root,
        project_id=project_id,
        all_projects=all_projects,
        consumer=consumer,
        poll_seconds=poll_seconds,
        max_events=max_events,
        retry_delay_seconds=retry_delay_seconds,
        max_retry_delay_seconds=max_retry_delay_seconds,
        max_retry_attempts=max_retry_attempts,
        delivery_timeout_seconds=delivery_timeout_seconds,
        remote=remote,
        t3_executable=t3_executable,
        allow_command_targets=allow_command_targets,
    )
    if os.name == "nt":
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.SetValueEx(
                key, RUN_VALUE, 0, winreg.REG_SZ, _windows_command_line(command)
            )
        if start:
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                close_fds=True,
            )
        return {"installed": "windows-run-key", "started": start}
    if sys.platform == "darwin":
        path = _plist_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as stream:
            plistlib.dump(
                {
                    "Label": LAUNCHD_LABEL,
                    "ProgramArguments": command,
                    "RunAtLoad": True,
                    "KeepAlive": {"SuccessfulExit": False},
                    "ThrottleInterval": 5,
                },
                stream,
            )
        if start:
            domain = f"gui/{os.getuid()}"
            _run("launchctl", "bootout", domain, str(path))
            result = _run("launchctl", "bootstrap", domain, str(path))
            if result.returncode:
                raise WakeRelayError(
                    "launchctl could not start the controller wake relay; run the "
                    "service command by hand to read the error: "
                    + " ".join(command)
                )
        return {"installed": "launchd", "started": start, "command": command}
    path = _unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(systemd_unit(command), encoding="utf-8")
    for step in (("daemon-reload",), ("enable", "--now" if start else "--quiet", SERVICE_NAME)):
        result = _run("systemctl", "--user", *step)
        if result.returncode:
            raise WakeRelayError(
                f"systemctl --user {' '.join(step)} failed: {(result.stderr or '').strip()[:300]}; "
                    "stop an existing unit with the same name or enable the user "
                    "session with `loginctl enable-linger`, then retry"
            )
    return {
        "installed": "systemd-user",
        "started": start,
        "command": command,
        "hint": "run `loginctl enable-linger` to keep it running after logout; "
        "`journalctl --user -u " + SERVICE_NAME + " -f` follows startup errors",
    }


def uninstall() -> dict[str, Any]:
    if os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.DeleteValue(key, RUN_VALUE)
        except FileNotFoundError:
            return {"removed": False}
        return {"removed": True, "note": "a running relay stops at logout or when ended"}
    if sys.platform == "darwin":
        path = _plist_path()
        if not path.exists():
            return {"removed": False}
        _run("launchctl", "bootout", f"gui/{os.getuid()}", str(path))
        path.unlink()
        return {"removed": True}
    path = _unit_path()
    if not path.exists():
        return {"removed": False}
    _run("systemctl", "--user", "disable", "--now", SERVICE_NAME)
    path.unlink()
    _run("systemctl", "--user", "daemon-reload")
    return {"removed": True}


def installed() -> str | None:
    if os.name == "nt":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                winreg.QueryValueEx(key, RUN_VALUE)
        except FileNotFoundError:
            return None
        return "windows-run-key"
    if sys.platform == "darwin":
        return "launchd" if _plist_path().exists() else None
    return "systemd-user" if _unit_path().exists() else None


def status(data_root: Path | str | None, *, consumer: str = DEFAULT_CONSUMER) -> dict[str, Any]:
    """Installation, process and queue facts an operator needs before debugging."""

    value: dict[str, Any] = {
        "service": installed(),
        "running": running(data_root),
        "log": str(log_path(data_root)),
    }
    try:
        state = _load_relay_state(data_root, consumer)
    except ValueError as exc:
        value["state_error"] = str(exc)[:400]
        return value
    value["consumer"] = consumer
    value["pending"] = len(state["pending"])
    value["exhausted"] = len(state["exhausted"])
    value["cursors"] = {
        project: int(cursor) for project, cursor in sorted(state["cursors"].items())
    }
    if state["pending"]:
        value["next_step"] = (
            "pending requests retry with backoff while the relay runs; look for "
            "controller.wake-failed events for the reason"
        )
    elif not value["running"] and not value["service"]:
        value["next_step"] = (
            "continuity controller wake-relay service install --project-id P   # or run "
            "continuity controller wake-relay --project-id P in the foreground"
        )
    return value


__all__ = [
    "LogFile",
    "WakeRelayError",
    "install",
    "installed",
    "log_path",
    "running",
    "serve_command",
    "single_instance",
    "status",
    "systemd_unit",
    "uninstall",
]
