"""Landlock signal scope for workers: a worker can signal only what it started.

Standard library only and no package imports: a host that runs a mirrored worker
gets a copy of this file and runs ``python3 -I <copy> -- <command> ...`` there.
"""

from __future__ import annotations

import ctypes
import os
import re
import select
import shutil
import signal
import sys
import time

SWITCH = "CONTINUITY_WORKER_KILL_GUARD"
# Set for a guarded command: /proc/<pid>/{cwd,fd,environ} of outside processes is
# unreadable there, so an "is this in use" check must not trust an empty result.
# Not a CONTINUITY_ name, which mirror scripts forward to hosts without the guard.
ACTIVE = "LANDLOCK_SIGNAL_SCOPE"
MINIMUM_ABI = 6
_ON = {"1", "on", "true", "yes"}
# Generic syscall numbers, the same on x86_64 and aarch64.
_CREATE_RULESET = 444
_RESTRICT_SELF = 446
_CREATE_RULESET_VERSION = 1
_SCOPE_SIGNAL = 1 << 1
_PR_SET_NO_NEW_PRIVS = 38
REPORT_SECONDS = 30
# A wrapper is a shell script with a line that runs ssh; its host is read from
# `H=${VAR:-host}` or `..._host=${VAR:-host}`, in the case arm of the invoked name first.
_SHELL_SCRIPT = re.compile(rb"#![^\n]*\b(?:ba|z|da)?sh\b")
_RUNS_SSH = re.compile(r"(?m)^[^#\n]*\bssh[ \t]")
_HOST = r"(?:H|\w*(?:HOST|host))=\$\{(\w+):-([^}\n]+)\}"
_SSH_OPTIONS_WITH_VALUE = "BbcDEeFIiJLlmOoPpQRSWw"


class _RulesetAttr(ctypes.Structure):
    _fields_ = [
        ("handled_access_fs", ctypes.c_uint64),
        ("handled_access_net", ctypes.c_uint64),
        ("scoped", ctypes.c_uint64),
    ]


def _libc():
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    return libc


def _checked(result, what):
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, f"{what}: {os.strerror(code)}")
    return result


def abi_version() -> int:
    """The kernel's Landlock ABI, or 0 without Landlock."""
    if not sys.platform.startswith("linux"):
        return 0
    result = _libc().syscall(
        ctypes.c_long(_CREATE_RULESET),
        None,
        ctypes.c_size_t(0),
        ctypes.c_uint32(_CREATE_RULESET_VERSION),
    )
    return max(result, 0)


def restrict() -> None:
    """Scope this thread and everything it starts; raises OSError when it cannot."""
    abi = abi_version()
    if abi < MINIMUM_ABI:
        raise OSError(
            f"Landlock signal scoping needs ABI {MINIMUM_ABI} or newer; this host reports {abi}"
        )
    libc = _libc()
    attr = _RulesetAttr(0, 0, _SCOPE_SIGNAL)
    ruleset = _checked(
        libc.syscall(
            ctypes.c_long(_CREATE_RULESET),
            ctypes.byref(attr),
            ctypes.c_size_t(ctypes.sizeof(attr)),
            ctypes.c_uint32(0),
        ),
        "landlock_create_ruleset",
    )
    try:
        zero = ctypes.c_ulong(0)
        _checked(
            libc.prctl(_PR_SET_NO_NEW_PRIVS, ctypes.c_ulong(1), zero, zero, zero),
            "no_new_privs",
        )
        _checked(
            libc.syscall(
                ctypes.c_long(_RESTRICT_SELF), ctypes.c_int(ruleset), ctypes.c_uint32(0)
            ),
            "landlock_restrict_self failed after no_new_privs was set",
        )
    finally:
        os.close(ruleset)


def enabled(environ) -> bool:
    """Off unless the switch says on."""
    return environ.get(SWITCH, "").strip().lower() in _ON


def _unguarded(reason):
    return "Worker started without the kill guard: " + str(reason)[:300]


def _ssh_destination(arguments):
    value_follows = False
    for argument in arguments:
        if value_follows:
            value_follows = False
        elif argument.startswith("-"):
            value_follows = len(argument) == 2 and argument[1] in _SSH_OPTIONS_WITH_VALUE
        else:
            return argument
    return "unknown"


def remote_host(command, environ, cwd=None):
    """The host a command hands its work to over ssh, or None when it stays here."""
    program = command[0]
    if os.path.basename(program) == "ssh":
        return _ssh_destination(command[1:])
    if os.path.basename(program) in {"bash", "sh", "zsh"} and len(command) > 1:
        program = command[1]
    if os.sep in program:
        path = os.path.join(cwd or os.curdir, program)
    else:
        path = shutil.which(program, path=environ.get("PATH"))
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as stream:
            head = stream.read(65536)
    except OSError:
        return None
    text = head.decode("utf-8", "replace")
    if not _SHELL_SCRIPT.match(head) or not _RUNS_SSH.search(text):
        return None
    name = re.escape(os.path.basename(program))  # a symlink's own name picks its arm
    found = re.search(rf"(?m)^[ \t]*{name}\)[^\n]*?\b{_HOST}", text) or re.search(
        rf"(?m)^{_HOST}", text
    )
    return (environ.get(found[1]) or found[2]) if found else "unknown"


def prepare(command, environ, cwd=None):
    """(argv to start, entry for the job record, pipe for the launcher's report or None).

    Pass the pipe's write end to the started process and then call confirm():
    until the launcher has reported, the entry is only what was asked for.
    """
    if not enabled(environ):
        return command, {"status": "off"}, None
    abi = abi_version()
    if abi < MINIMUM_ABI:
        reason = f"this host reports Landlock ABI {abi}, signal scoping needs {MINIMUM_ABI}"
        return command, {"status": "unavailable", "warning": _unguarded(reason)}, None
    program = command[0]
    if os.sep in program:
        program = os.path.join(cwd or os.curdir, program)
    if not shutil.which(program, path=environ.get("PATH")):
        return command, {"status": "on"}, None  # let the caller's spawn report it
    host = remote_host(command, environ, cwd)
    entry = {"status": "on"}
    if host:
        entry = {
            "status": "launcher-only",
            "host": host,
            "warning": (
                f"Guarded on this host only: the worker on {host}, and what it runs back "
                "over ssh, is not guarded unless the launcher runs there."
            ),
        }
    report = os.pipe()
    launcher = [sys.executable, "-I", os.path.abspath(__file__), "--report-fd", str(report[1])]
    return [*launcher, "--", *command], entry, report


def confirm(entry, report, timeout=REPORT_SECONDS):
    """The entry as the launcher says it turned out; closes both ends of the pipe."""
    if report is None:
        return entry
    reading, writing = report
    os.close(writing)
    said = b""
    deadline = time.monotonic() + timeout
    poller = select.poll()
    poller.register(reading, select.POLLIN)
    try:
        while poller.poll(max(0.0, deadline - time.monotonic()) * 1000):
            chunk = os.read(reading, 4096)
            if not chunk:
                break
            said += chunk
    finally:
        os.close(reading)
    answer = said.decode("utf-8", "replace").strip()
    if answer == "on":
        return entry
    return {
        **entry,
        "status": "unavailable",
        "warning": _unguarded(answer or "the launcher did not report"),
    }


def note(entry):
    """A short mention for job listings and reports; None for a plain on or off."""
    if not isinstance(entry, dict) or not entry.get("status"):
        return None
    if entry["status"] in {"on", "off"} and not entry.get("warning"):
        return None
    host = f" host={entry['host']}" if entry.get("host") else ""
    return f"kill_guard={entry['status']}{host}"


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    report = None
    if argv[:1] == ["--report-fd"] and len(argv) > 1:
        report = int(argv[1])
        del argv[:2]
    if argv[:1] == ["--"]:
        del argv[0]
    if not argv:
        print("usage: worker_kill_guard.py -- <command> [args ...]", file=sys.stderr)
        return 64
    answer = "off"
    if enabled(os.environ):
        try:
            restrict()
            os.environ[ACTIVE] = "1"
            answer = "on"
        except OSError as exc:
            answer = str(exc)
            print(_unguarded(exc), file=sys.stderr, flush=True)
    if report is not None:
        os.write(report, answer.encode()[:512])
        os.close(report)
    # Python ignores these at start, and an exec'd command would inherit that.
    for name in ("SIGPIPE", "SIGXFSZ"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_DFL)
    try:
        os.execvp(argv[0], argv)
    except OSError as exc:
        print(f"{argv[0]}: {exc.strerror}", file=sys.stderr)
        return 127


if __name__ == "__main__":
    raise SystemExit(main())
