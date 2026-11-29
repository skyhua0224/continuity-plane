"""What a worker process actually runs under, sampled from its own process.

Auto-nice daemons such as ananicy change the scheduling class of a process
after it starts, matching its name, and every child inherits that class. A
worker launched from a demoted shell therefore runs SCHED_IDLE although
nothing in the dispatch said so, and timing or netem work done there is void.
A dispatch samples the launching process before the worker starts (what the
worker inherits) and the worker's own /proc entries while it runs. Both are
stored with the job; a card declares what it needs with
``task update --requires`` and an unmet need warns, or refuses when the card or
project policy says so.

Nothing here raises because a field cannot be observed. On a platform without
/proc, or for a process that already exited, the field is None and its name is
listed in ``unknown``.
"""

from __future__ import annotations

import ctypes
import os
import platform
import shutil
import subprocess
import sys
from datetime import UTC, datetime

SCHEMA = "context.worker-runtime-env/v1alpha1"
CAP_NET_ADMIN = 12
CAP_SYS_ADMIN = 21
# Linux sched(7) policies as returned by sched_getscheduler(2) and written to
# the policy column of /proc/<pid>/stat.
SCHED_POLICIES = {0: "normal", 1: "fifo", 2: "rr", 3: "batch", 5: "idle", 6: "deadline"}
# ioprio(7) classes: the top three bits of the value ioprio_get(2) returns.
IOPRIO_CLASSES = {0: "none", 1: "realtime", 2: "best-effort", 3: "idle"}
NETNS_PROBE = ("unshare", "-rn", "true")
POLICIES = ("warn", "reject")

# The fields every sample records; the ones a requirement can be about and the
# ones a later sample is compared on.
OBSERVED = (
    "scheduler",
    "nice",
    "ionice",
    "cgroup",
    "cap_net_admin",
    "netns",
    "cpu_affinity",
)
# What stays in events, job history and `worker jobs` rows.
COMPACT = (
    "scheduler",
    "nice",
    "ionice",
    "cgroup",
    "cap_net_admin",
    "cap_sys_admin",
    "netns",
    "netns_error",
    "cpu_affinity",
    "cpu_count",
    "unknown",
)

_PROBE_TIMEOUT_SECONDS = 5
_TEXT_LIMIT = 512
_IOPRIO_WHO_PROCESS = 1
# SYS_ioprio_get per architecture (libc does not wrap it). Machines that share
# the generic table (aarch64, riscv64, loongarch64) use the same number.
_IOPRIO_GET_SYSCALL = {
    "x86_64": 252,
    "i386": 290,
    "i686": 290,
    "aarch64": 31,
    "riscv64": 31,
    "loongarch64": 31,
    "armv6l": 314,
    "armv7l": 314,
    "armv8l": 314,
    "ppc64": 274,
    "ppc64le": 274,
    "s390x": 283,
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _stat_field(pid, index):
    """Field of /proc/<pid>/stat counted after the closing paren of comm."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as stream:
            content = stream.read()
        return int(content.rsplit(")", 1)[1].split()[index])
    except (OSError, ValueError, IndexError, UnicodeError):
        return None


def _proc_status(pid):
    """Selected /proc/<pid>/status columns, or an empty dict when unreadable."""
    wanted = {"CapEff", "Cpus_allowed_list"}
    fields = {}
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as stream:
            for line in stream:
                key, separator, value = line.partition(":")
                if separator and key in wanted:
                    fields[key] = value.strip()
    except (OSError, ValueError, UnicodeError):
        return {}
    return fields


def _cpu_ranges(cpus):
    """Compact `0-3,8` form of a CPU set, like Cpus_allowed_list."""
    ranges = []
    start = previous = None
    for number in sorted(set(cpus)):
        if previous is None or number != previous + 1:
            if previous is not None:
                ranges.append((start, previous))
            start = number
        previous = number
    if previous is not None:
        ranges.append((start, previous))
    return ",".join(f"{a}-{b}" if a != b else f"{a}" for a, b in ranges) or None


def _cpu_set(text):
    """Expand a `0-3,8` list; None when it does not parse."""
    cpus = set()
    for part in str(text or "").split(","):
        bounds, sep, end = part.strip().partition("-")
        try:
            cpus.update(range(int(bounds), int(end) + 1) if sep else {int(bounds)})
        except ValueError:
            return None
    return cpus or None


def _has(mask, bit):
    return None if mask is None else bool(mask >> bit & 1)


def _scheduler(pid):
    try:
        code = os.sched_getscheduler(pid)
    except AttributeError:
        code = _stat_field(pid, 38)  # policy column
    except OSError:
        code = None
    return {
        "scheduler": SCHED_POLICIES.get(code) if code is not None else None,
        "scheduler_code": code,
    }


def _nice(pid):
    try:
        nice = os.getpriority(os.PRIO_PROCESS, pid)
    except AttributeError:
        nice = _stat_field(pid, 16)  # nice column
    except (OSError, ValueError):
        nice = None
    return {"nice": nice}


def _ionice_cli(pid):
    """`ionice -p PID` output: `idle`, `none`, or `best-effort: prio 4`."""
    ionice = shutil.which("ionice")
    if ionice is None:
        return {}
    try:
        completed = subprocess.run(
            [ionice, "-p", str(pid)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if completed.returncode != 0:
        return {}
    name, _, rest = completed.stdout.strip().lower().partition(":")
    if name.strip() not in IOPRIO_CLASSES.values():
        return {}
    level = None
    if "prio" in rest:
        try:
            level = int(rest.split("prio")[-1].strip())
        except ValueError:
            level = None
    return {"ionice": name.strip(), "ionice_level": level}


def _ionice(pid):
    number = _IOPRIO_GET_SYSCALL.get(platform.machine().lower())
    if number is not None and sys.platform.startswith("linux"):
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            libc.syscall.restype = ctypes.c_long
            value = libc.syscall(
                ctypes.c_long(number), ctypes.c_int(_IOPRIO_WHO_PROCESS), ctypes.c_int(pid)
            )
        except (OSError, AttributeError, ValueError):
            value = -1
        if value >= 0:
            return {
                "ionice": IOPRIO_CLASSES.get(value >> 13),
                "ionice_level": value & 0x1FFF,
            }
    return _ionice_cli(pid)


def _cgroup(pid):
    try:
        with open(f"/proc/{pid}/cgroup", encoding="utf-8") as stream:
            lines = [line.strip() for line in stream if line.strip()]
    except (OSError, ValueError, UnicodeError):
        return {"cgroup": None}
    unified = [line[3:] for line in lines if line.startswith("0::")]
    value = unified[0] if unified else "; ".join(lines)
    return {"cgroup": value[:_TEXT_LIMIT] or None}


def _capabilities(status):
    effective = status.get("CapEff")
    try:
        mask = int(effective, 16) if effective is not None else None
    except ValueError:
        mask = None
    return {
        "cap_eff": effective,
        "cap_net_admin": _has(mask, CAP_NET_ADMIN),
        "cap_sys_admin": _has(mask, CAP_SYS_ADMIN),
    }


def _affinity(pid, status):
    try:
        cpus = set(os.sched_getaffinity(pid))
    except AttributeError:
        cpus = _cpu_set(status.get("Cpus_allowed_list"))
    except (OSError, ValueError):
        cpus = None
    if cpus is None:
        return {"cpu_affinity": None, "cpu_count": None}
    return {"cpu_affinity": _cpu_ranges(cpus), "cpu_count": len(cpus)}


def _netns():
    """Whether this process can create a user and network namespace.

    The probe runs where the sample is taken: the supervisor that spawns the
    worker, or the dispatcher before it launches. The worker inherits both
    credentials and cgroup, so the answer applies to it. It creates a
    namespace, runs `true` and exits; nothing stays behind.
    """
    if not sys.platform.startswith("linux"):
        return {}
    unshare = shutil.which(NETNS_PROBE[0])
    if unshare is None:
        return {"netns": None, "netns_error": "unshare not found"}
    try:
        completed = subprocess.run(
            [unshare, *NETNS_PROBE[1:-1], shutil.which(NETNS_PROBE[-1]) or NETNS_PROBE[-1]],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"netns": None, "netns_error": str(exc)[:200]}
    if completed.returncode == 0:
        return {"netns": True}
    detail = completed.stderr.strip() or completed.stdout.strip()
    return {
        "netns": False,
        "netns_error": (detail or f"exit status {completed.returncode}")[:200],
    }


def sample(pid=None, *, probe_netns=True):
    """One observation of a process; of the calling process when pid is None.

    probe_netns=False skips the namespace probe, which starts a process: whether
    a namespace can be created does not change while a job runs.
    """
    pid = os.getpid() if pid is None else pid
    status = _proc_status(pid)
    value = {
        "schema_version": SCHEMA,
        "sampled_at": _now(),
        "pid": pid,
        "platform": sys.platform,
        "scheduler": None,
        "scheduler_code": None,
        "nice": None,
        "ionice": None,
        "ionice_level": None,
        "cgroup": None,
        "cap_net_admin": None,
        "cap_sys_admin": None,
        "cap_eff": None,
        "netns": None,
        "netns_error": None,
        "cpu_affinity": None,
        "cpu_count": None,
    }
    value.update(_scheduler(pid))
    value.update(_nice(pid))
    value.update(_ionice(pid))
    value.update(_cgroup(pid))
    value.update(_capabilities(status))
    value.update(_affinity(pid, status))
    if probe_netns:
        value.update(_netns())
    value["unknown"] = [name for name in OBSERVED if value.get(name) is None]
    return value


def compact(sample):
    """The sample as kept in events, job history and `worker jobs` rows."""
    return {key: sample[key] for key in COMPACT if sample.get(key) is not None}


def summary(sample):
    """One readable line: `sched=idle nice=16 ionice=idle netns=yes ...`."""

    def show(name):
        value = sample.get(name)
        if value is None:
            return "unknown"
        return "yes" if value is True else "no" if value is False else str(value)

    parts = [
        f"sched={show('scheduler')}",
        f"nice={show('nice')}",
        f"ionice={show('ionice')}",
        f"netns={show('netns')}",
        f"cap_net_admin={show('cap_net_admin')}",
        f"cpus={show('cpu_affinity')}",
    ]
    if sample.get("cgroup"):
        parts.append(f"cgroup={sample['cgroup']}")
    return " ".join(parts)


def changed(previous, current):
    """Observed fields whose value differs between two samples; none for a first sample."""
    if previous is None:
        return []
    return [
        {"field": name, "from": previous.get(name), "to": current.get(name)}
        for name in OBSERVED
        if previous.get(name) != current.get(name)
    ]


# Requirement names a card may declare. `state` maps a sample to met, unmet or
# unknown; causes and fixes are host-level guidance shown with every warning.
REQUIREMENTS = {
    "normal-sched": {
        "expected": "a scheduler policy other than SCHED_IDLE",
        "state": lambda s: (
            "unknown" if s.get("scheduler") is None else "unmet" if s["scheduler"] == "idle" else "met"
        ),
        "observed": lambda s: (
            f"scheduler={s.get('scheduler') or 'unknown'}"
            + (f" (SCHED_IDLE), nice={s['nice']}" if s.get("scheduler") == "idle" else "")
        ),
        "causes": [
            "ananicy or another auto-nice daemon demoted the launching process by name "
            "after it started; every child inherits SCHED_IDLE and the nice value",
            "the session or service that launched this dispatch was itself started idle "
            "(systemd CPUSchedulingPolicy=idle, chrt -i, or a parent the daemon had already demoted)",
        ],
        "fixes": [
            "find the rule that matched and drop its sched/nice entries (rules live under "
            "/etc/ananicy.d/; `systemctl restart ananicy-cpp` or `systemctl restart ananicy`), "
            "then relaunch the dispatcher from a process that is not demoted",
            "or start the dispatcher from a fresh user unit so it does not inherit the shell: "
            "`systemd-run --user --collect --unit=continuity-dispatch continuity dispatch ... --background`",
            "a demoted unprivileged process cannot restore itself: `chrt -o -p 0 PID` and "
            "`renice -n 0 -p PID` need CAP_SYS_NICE or a raised RLIMIT_NICE, so ask the host "
            "administrator when neither rule fix nor relaunch is possible",
        ],
    },
    "netns": {
        "expected": "the worker can create a network namespace (`unshare -rn true` succeeds)",
        "state": lambda s: (
            "unknown" if s.get("netns") is None else "met" if s["netns"] else "unmet"
        ),
        "observed": lambda s: (
            "cannot create a network namespace: "
            + (s.get("netns_error") or "unshare -rn true failed")
            if s.get("netns") is False
            else "netns=" + ("unknown" if s.get("netns") is None else "yes")
        ),
        "causes": [
            "the launching process has no CAP_SYS_ADMIN/CAP_NET_ADMIN and unprivileged user "
            "namespaces are disabled or restricted (kernel.unprivileged_userns_clone=0, "
            "kernel.apparmor_restrict_unprivileged_userns=1, user.max_user_namespaces=0)",
            "util-linux `unshare` is not installed where the dispatcher runs",
        ],
        "fixes": [
            "enable unprivileged user namespaces on the host, or dispatch from a system "
            "service that holds AmbientCapabilities=CAP_NET_ADMIN CAP_SYS_ADMIN (user units "
            "cannot hold capabilities)",
            "or run netem work on a host that can create namespaces, declaring `--requires "
            "netns` only on cards that need it",
        ],
    },
    "cap-net-admin": {
        "expected": "CAP_NET_ADMIN in the worker's effective capability set",
        "state": lambda s: (
            "unknown" if s.get("cap_net_admin") is None else "met" if s["cap_net_admin"] else "unmet"
        ),
        "observed": lambda s: (
            "cap_net_admin="
            + ("unknown" if s.get("cap_net_admin") is None else "yes" if s["cap_net_admin"] else "no")
            + (f" (CapEff={s['cap_eff']})" if s.get("cap_eff") else "")
        ),
        "causes": [
            "the launching process has no CAP_NET_ADMIN in its effective set, which is the "
            "normal state of an unprivileged login session",
        ],
        "fixes": [
            "dispatch from a system service with AmbientCapabilities=CAP_NET_ADMIN or from a "
            "root shell when the work must change the host network namespace",
            "or, when the work only needs a namespace of its own, require `netns` instead: "
            "`unshare -rn` provides CAP_NET_ADMIN inside the new user and network namespace",
        ],
    },
}


def validate_requirements(names, policy):
    """Normalized {requires, policy} for a card, or None when nothing is declared."""
    requires = list(dict.fromkeys(names or []))
    unknown = [name for name in requires if name not in REQUIREMENTS]
    if unknown:
        raise ValueError(
            f"unknown runtime requirement {', '.join(repr(n) for n in unknown)}; "
            f"valid requirements: {', '.join(REQUIREMENTS)}"
        )
    if len(requires) > 16 or any(not isinstance(n, str) for n in requires):
        raise ValueError("requires must name up to 16 distinct runtime requirements")
    if policy is not None and policy not in POLICIES:
        raise ValueError(
            f"requires policy {policy!r} is invalid; valid policies: {', '.join(POLICIES)}"
        )
    if not requires and policy is None:
        return None
    return {"requires": requires, "policy": policy}


def check(sample, requires):
    """met/unmet/unknown for each declared requirement against one sample."""
    unmet, unknown = [], []
    for name in requires:
        spec = REQUIREMENTS[name]
        state = spec["state"](sample)
        if state == "unmet":
            unmet.append(
                {
                    "requirement": name,
                    "observed": spec["observed"](sample),
                    "expected": spec["expected"],
                    "causes": list(spec["causes"]),
                    "fixes": list(spec["fixes"]),
                }
            )
        elif state == "unknown":
            unknown.append(name)
    status = "unmet" if unmet else "unknown" if unknown else "met"
    return {"status": status, "unmet": unmet, "unknown": unknown}


def preflight(requires, *, policy, ignore=False):
    """Check the launching process before a worker starts.

    The launcher is sampled because the worker inherits its scheduling class,
    nice value, credentials and cgroup. `action` is what the dispatch does:
    proceed, warn (policy warn), reject (policy reject) or ignored
    (--ignore-runtime-requirements).
    """
    launch = sample()
    verdict = check(launch, requires)
    action = "proceed"
    if verdict["status"] == "unmet":
        action = "ignored" if ignore else "reject" if policy == "reject" else "warn"
    return {
        "requires": list(requires),
        "policy": policy,
        "status": verdict["status"],
        "action": action,
        "unmet": verdict["unmet"],
        "unknown": verdict["unknown"],
        "launch_runtime_env": compact(launch),
    }
