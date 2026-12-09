"""Login service management for ``continuity web``.

Follows ``controller_wake_service.py``: Linux installs a systemd user unit
named ``continuity-web`` (restarting on install so changes take effect),
macOS installs a launchd agent and Windows uses the per-user Run key.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any

from .collaboration_registry import default_data_root
from . import web_server_info

SERVICE_NAME = "continuity-web"
LAUNCHD_LABEL = "io.github.continuity-plane.web"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_VALUE = "ContinuityWebBoard"


class WebServiceError(RuntimeError):
    """Raised when installing or managing the web board service fails."""


def _data_dir(data_root: Path | str | None) -> Path:
    return Path(data_root) if data_root is not None else default_data_root()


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
    host: str = "127.0.0.1",
    port: int = 8765,
    token_file: Path | str | None = None,
    public_url: str | None = None,
    allow_cidrs: tuple[str, ...] | list[str] = (),
    background: bool = True,
) -> list[str]:
    """The exact foreground command the login service runs."""
    package = __package__ or "continuity_plane"
    root = _data_dir(data_root).resolve()
    command = [
        _interpreter(background),
        "-m",
        f"{package}.cli",
        "web",
        "--host",
        str(host),
        "--port",
        str(int(port)),
        "--data-root",
        str(root),
    ]
    if token_file:
        command += ["--token-file", str(Path(token_file).resolve())]
    if public_url:
        command += ["--public-url", str(public_url)]
    for cidr in allow_cidrs or ():
        if cidr:
            command += ["--allow-cidr", str(cidr)]
    return command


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
        "Description=Continuity read-only web board\n"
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
    host: str = "127.0.0.1",
    port: int = 8765,
    token_file: Path | str | None = None,
    public_url: str | None = None,
    allow_cidrs: tuple[str, ...] | list[str] = (),
    start: bool = True,
) -> dict[str, Any]:
    command = serve_command(
        data_root,
        host=host,
        port=port,
        token_file=token_file,
        public_url=public_url,
        allow_cidrs=allow_cidrs,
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
        return {
            "installed": "windows-run-key",
            "service": SERVICE_NAME,
            "started": start,
            "command": command,
        }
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
                raise WebServiceError(
                    "launchctl could not start the web board service; run the "
                    "service command by hand to read the error: "
                    + " ".join(command)
                )
        return {
            "installed": "launchd",
            "service": SERVICE_NAME,
            "started": start,
            "command": command,
        }
    path = _unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    unit = systemd_unit(command)
    previous = path.read_text(encoding="utf-8") if path.exists() else None
    path.write_text(unit, encoding="utf-8")
    steps: list[tuple[str, ...]] = [
        ("daemon-reload",),
        ("enable", "--quiet", SERVICE_NAME),
    ]
    if start:
        # restart, not enable --now: a running unit must pick up a new command.
        steps.append(("restart", SERVICE_NAME))
    for step in steps:
        result = _run("systemctl", "--user", *step)
        if result.returncode:
            raise WebServiceError(
                f"systemctl --user {' '.join(step)} failed: {(result.stderr or '').strip()[:300]}; "
                "stop an existing unit with the same name or enable the user "
                "session with `loginctl enable-linger`, then retry"
            )
    return {
        "installed": "systemd-user",
        "service": SERVICE_NAME,
        "unit_path": str(path),
        "started": start,
        "changed": previous != unit,
        "replaced": previous is not None and previous != unit,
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
            return {"removed": False, "service": SERVICE_NAME}
        return {
            "removed": True,
            "service": SERVICE_NAME,
            "note": "a running server stops at logout or when ended",
        }
    if sys.platform == "darwin":
        path = _plist_path()
        if not path.exists():
            return {"removed": False, "service": SERVICE_NAME}
        _run("launchctl", "bootout", f"gui/{os.getuid()}", str(path))
        path.unlink()
        return {"removed": True, "service": SERVICE_NAME}
    path = _unit_path()
    if not path.exists():
        return {"removed": False, "service": SERVICE_NAME}
    _run("systemctl", "--user", "disable", "--now", SERVICE_NAME)
    path.unlink()
    _run("systemctl", "--user", "daemon-reload")
    return {"removed": True, "service": SERVICE_NAME}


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


def status(data_root: Path | str | None = None) -> dict[str, Any]:
    """Return service installation state and current live board URL."""
    url = web_server_info.current_url(data_root)
    info = web_server_info.read_server_info(data_root) if url else None
    svc = installed()
    result: dict[str, Any] = {
        "service": svc,
        "service_name": SERVICE_NAME,
        "running": url is not None,
        "url": url,
        "server_info_path": str(web_server_info.server_info_path(data_root)),
    }
    if info is not None:
        result["pid"] = info.get("pid")
        result["started_at"] = info.get("started_at")
    if not result["running"] and not svc:
        result["next_step"] = (
            "continuity web service install   # or run `continuity web` in the foreground"
        )
    return result


__all__ = [
    "LAUNCHD_LABEL",
    "SERVICE_NAME",
    "WebServiceError",
    "install",
    "installed",
    "serve_command",
    "status",
    "systemd_unit",
    "uninstall",
]
