"""Data for the in-chat owner panel: what waits for the owner, and what is running.

Sessions never build this view themselves. A short-lived collector process reads
the project files, writes one small cache file and exits, so a long-lived MCP
server does not keep tens of megabytes of task and job records in memory. Every
session reads that cache; an old cache is returned at once and refreshed behind
the reader. Open questions are read live, because an answer must show immediately.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from . import owner_questions, web_server_info
from .collaboration_registry import default_data_root, list_projects, project_data_dir

SCHEMA = "context.owner-panel/v1alpha1"
CACHE_NAME = "owner-panel.json"
# Optional per-installation file: ``project_names`` {project_id: name},
# ``quota_labels`` {model or account: name, or null to hide it} and
# ``quota_sources`` (see _read_source).
SETTINGS_NAME = "owner-panel-settings.json"
REFRESH_SECONDS = 15
FIRST_BUILD_SECONDS = 30
QUOTA_REFRESH_SECONDS = 300
QUOTA_MAX_AGE = timedelta(hours=24)
SILENT_SECONDS = 3600
# A job has no process for a moment while it starts, retries or hands over.
NO_PROCESS_SECONDS = 120
MAX_SOURCE_BYTES = 1024 * 1024
DONE_WINDOW = timedelta(hours=48)
MAX_HOME_BYTES = 60 * 1024
MAX_SUMMARY_BYTES = 2048
PROGRESS_CHARS = 300
PROGRESS_STEPS = 5
TAIL_BYTES = (256 * 1024, 2 * 1024 * 1024)
ACTIVE = frozenset({"running", "dispatched"})
# Reviews and scouting are how the work is checked, not what it delivered.
INTERNAL_MODES = frozenset({"review", "scout"})
_RECOMMENDED = re.compile(r"[（(]\s*(?:推荐|recommended)\s*[）)]", re.IGNORECASE)
_HAN = re.compile(r"[\u4e00-\u9fff]")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _time(value: Any) -> datetime | None:
    """Read an ISO string, or epoch seconds or milliseconds; None when unreadable."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, UTC)
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError):
        return None
    return parsed if parsed.tzinfo else None


def _load(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def reply_link_enabled(data_root):
    """Whether replies that change state should carry the board link. On unless the owner turned it off."""
    return _load(Path(data_root) / SETTINGS_NAME).get("reply_link") is not False


def _clean(text: str) -> str:
    from .vocabulary_memory import _SECRET_RE

    # The page shows plain text, so Markdown code and bold marks are only noise.
    plain = _ANSI.sub("", text).replace("`", "").replace("**", "")
    value = " ".join(_CONTROL.sub("", plain).split())[:PROGRESS_CHARS]
    return "" if _SECRET_RE.search(value) else value


# --- what an executor last said ---------------------------------------------


def _said(row: Any) -> str:
    """Text an executor wrote for people in one output row, or an empty string."""
    if not isinstance(row, dict):
        return ""
    item = row.get("item")
    if isinstance(item, dict) and item.get("type") == "agent_message":
        return str(item.get("text") or "")
    message = row.get("message") if isinstance(row.get("message"), dict) else row
    if row.get("type") == "assistant" or message.get("role") == "assistant":
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return " ".join(
                str(part.get("text") or "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
    return ""


def progress(log: Path, limit: int = PROGRESS_STEPS) -> list[str]:
    """The executor's latest remarks, newest first. Reads only the end of the log."""
    found: list[str] = []
    for window in TAIL_BYTES:
        try:
            with log.open("rb") as stream:
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - window))
                raw = stream.read(window)
        except OSError:
            return []
        found = []
        for line in raw.splitlines():
            # Tool output rows are large and never hold a remark.
            if b"agent_message" not in line and b"assistant" not in line:
                continue
            try:
                text = _clean(_said(json.loads(line)))
            except ValueError:
                continue
            if text and (not found or found[-1] != text):
                found.append(text)
        if found or size <= window:
            break
    return found[::-1][:limit]


# --- collector ----------------------------------------------------------------


def _active_jobs(data_root: Path, project_id: str, now: datetime, closing) -> list[dict[str, Any]]:
    from .supervisor import process_state

    directory = project_data_dir(data_root, project_id)
    rows = []
    for task_id, entry in _load(directory / "worker-jobs.json").items():
        if isinstance(entry, dict) and entry.get("closing") and (at := _time(entry.get("closing_at"))):
            if now - at < DONE_WINDOW:
                closing.append({"project_id": project_id, "task_id": task_id,
                                "sentence": entry["closing"], "at": at.isoformat()})
        if not isinstance(entry, dict) or entry.get("status") not in ACTIVE:
            continue
        job_id = str(entry.get("job_id") or "")
        job_dir = directory / "worker-jobs" / job_id
        job = {**entry, **_load(job_dir / "job.json")} if job_id else entry
        if job.get("status") not in ACTIVE:
            continue
        log = job_dir / "output.jsonl"
        started = _time(job.get("started_at")) or _time(job.get("dispatched_at"))
        try:
            last = datetime.fromtimestamp(log.stat().st_mtime, UTC)
        except OSError:
            last = started or now
        host = job.get("runner_host")
        states = {
            process_state(job.get(f"{role}_pid"), job.get(f"{role}_identity"), host)
            for role in ("runner", "worker")
        }
        silent = max(0, int((now - last).total_seconds()))
        waiting = bool(job.get("auto_resume_waiting"))
        stuck = None
        if waiting:
            pass
        elif not states & {"alive", "remote"} and silent >= NO_PROCESS_SECONDS:
            stuck = "no-process"
        elif silent >= SILENT_SECONDS:
            stuck = "silent"
        rows.append(
            {
                "project_id": project_id,
                "task_id": task_id,
                "job_id": job_id,
                "model": job.get("model"),
                "started_at": started.isoformat() if started else None,
                "silent_seconds": silent,
                "waiting": waiting,
                "stuck": stuck,
                "progress": (progress(log, 1) or [""])[0],
            }
        )
    return rows


def _project(data_root: Path, project_id: str, now: datetime) -> dict[str, Any]:
    tasks = _load(project_data_dir(data_root, project_id) / "dispatch.json").get("tasks")
    cards = {
        card.get("task_id"): card
        for card in (tasks.values() if isinstance(tasks, dict) else tasks or [])
        if isinstance(card, dict)
    }
    closing = []
    jobs = _active_jobs(data_root, project_id, now, closing)
    for job in jobs:
        card = cards.get(job["task_id"]) or {}
        job["title"] = card.get("title") or job["task_id"]
        job["objective"] = card.get("objective") or ""
    done = []
    for task_id, card in cards.items():
        changed = _time(card.get("updated_at"))
        if (
            card.get("status") in {"completed", "merged"}
            and card.get("mode") not in INTERNAL_MODES
            and changed
            and now - changed < DONE_WINDOW
        ):
            done.append(
                {
                    "project_id": project_id,
                    "task_id": task_id,
                    "title": card.get("title") or task_id,
                    "at": changed.isoformat(),
                }
            )
    from .disk_headroom import current as disk_headroom, observe as observe_disk_headroom

    headroom = disk_headroom(data_root / "work", data_root)
    observe_disk_headroom(data_root, project_id, headroom)
    return {"jobs": jobs, "done": done, "closing": closing, "disk_headroom": headroom}


def _dig(value: Any, path: str) -> Any:
    for key in path.split("."):
        value = value.get(key) if isinstance(value, dict) else None
    return value


def _number(value: Any) -> float | None:
    try:
        return None if isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def _read_source(source: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Run or read one configured quota source.

    ``{"label", "command": [...] | "file": path, "windows": [{"name", "used",
    "resets", "observed", "limit", "unit"}]}``. ``used`` is a dotted JSON path, or
    a regular expression with one group when the output is plain text. ``limit``
    turns an amount (for example money spent today) into a percentage.
    """
    label = str(source.get("label") or "")
    try:
        if source.get("command"):
            with tempfile.TemporaryFile() as output:
                run = subprocess.run(
                    [str(part) for part in source["command"]],
                    stdin=subprocess.DEVNULL,
                    stdout=output,
                    stderr=subprocess.DEVNULL,
                    timeout=45,
                    check=False,
                )
                output.seek(0)
                text = output.read(MAX_SOURCE_BYTES).decode("utf-8", "replace")
            if run.returncode or not text.strip():
                return {"label": label, "windows": [], "reason": "query-failed"}
        else:
            with Path(str(source["file"])).expanduser().open("rb") as stream:
                text = stream.read(MAX_SOURCE_BYTES).decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return {"label": label, "windows": [], "reason": "query-timeout"}
    except (OSError, KeyError, ValueError):
        return {"label": label, "windows": [], "reason": "source-unavailable"}
    try:
        document = json.loads(text)
    except ValueError:
        document = None
    windows = []
    for window in source.get("windows") or []:
        pattern = str(window.get("used") or "")
        if document is None:
            try:
                match = re.search(pattern, text) if pattern else None
            except re.error:
                match = None
            amount = _number(match.group(1)) if match and match.groups() else None
        else:
            amount = _number(_dig(document, pattern))
        if amount is None:
            continue
        limit = _number(window.get("limit"))
        resets = _time(_dig(document, window["resets"])) if window.get("resets") else None
        observed = (
            _time(_dig(document, window["observed"])) if window.get("observed") else now
        ) or now
        windows.append(
            {
                "name": str(window.get("name") or "default"),
                "used_percent": round(amount * 100 / limit, 1) if limit else amount,
                "amount": amount if limit else None,
                "limit": limit,
                "unit": window.get("unit"),
                "resets_at": resets.isoformat() if resets else None,
                "observed_at": observed.isoformat(),
            }
        )
    return {"label": label, "windows": windows, "reason": None if windows else "no-reading"}


def _recorded_quota(data_root: Path, project_ids: list[str]) -> list[dict[str, Any]]:
    """Readings Continuity took itself. Each project keeps its own copy of one account."""
    rows = []
    for project_id in project_ids:
        models = _load(project_data_dir(data_root, project_id) / "subscription-quota.json").get("models")
        for item in (models or {}).values():
            if not isinstance(item, dict):
                continue
            origin = item.get("collection_origin") if isinstance(item.get("collection_origin"), dict) else {}
            resets, observed = _time(item.get("resets_at")), _time(item.get("observed_at"))
            used = _number(item.get("used_percent"))
            if resets is None or observed is None or used is None:
                continue
            account = item.get("account_id") or ":".join(
                str(origin.get(key) or "") for key in ("provider", "profile_sha256")
            )
            rows.append(
                {
                    "provider": str(origin.get("provider") or item.get("provider") or ""),
                    "account": str(account),
                    "model": str(item.get("model") or ""),
                    "name": str(item.get("window_type") or "default"),
                    "used_percent": used,
                    "resets_at": resets.isoformat(),
                    "observed_at": observed.isoformat(),
                }
            )
    return rows


def _usable(window: dict[str, Any], now: datetime) -> bool:
    """A reading ends with its window. Without a reset time it ends after a day."""
    observed, resets = _time(window.get("observed_at")), _time(window.get("resets_at"))
    if observed is None:
        return False
    if resets is None:
        return now - observed < QUOTA_MAX_AGE
    if resets <= now:
        return False
    # A used-up window stays used up until it resets; any other figure goes stale.
    return now - observed < QUOTA_MAX_AGE or window.get("used_percent", 0) >= 100


def merge_quota(
    recorded: list[dict[str, Any]],
    sources: list[dict[str, Any]],
    labels: dict[str, str | None],
    now: datetime,
) -> list[dict[str, Any]]:
    """One row per account, newest usable reading per window, unreadable ones named."""
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in recorded:
        key = (row["account"], row["model"], row["name"])
        if _usable(row, now) and (key not in latest or row["observed_at"] > latest[key]["observed_at"]):
            latest[key] = row
    merged: dict[str, dict[str, dict[str, Any]]] = {}

    def keep(label: str, window: dict[str, Any]) -> None:
        windows = merged.setdefault(label, {})
        current = windows.get(window["name"])
        if current is None or window["observed_at"] > current["observed_at"]:
            windows[window["name"]] = window

    # Models that drain one allowance report the same figure and reset time.
    shared: dict[tuple[str, float, str, str], list[dict[str, Any]]] = {}
    for row in latest.values():
        shared.setdefault(
            (row["account"], row["used_percent"], row["resets_at"], row["name"]), []
        ).append(row)
    for rows in shared.values():
        first = max(rows, key=lambda row: row["observed_at"])
        models = sorted({row["model"] for row in rows if row["model"]})
        names = [*models, first["account"], first["provider"]]
        label = next((labels[name] for name in names if name in labels), "")
        if label is None:
            continue
        label = label or " ".join(filter(None, [first["provider"], ", ".join(models)]))
        keep(label, {key: first[key] for key in ("name", "used_percent", "resets_at", "observed_at")})
    reasons: dict[str, str] = {}
    for source in sources:
        usable = [window for window in source.get("windows") or [] if _usable(window, now)]
        for window in usable:
            keep(source["label"], window)
        if not usable:
            reasons[source["label"]] = source.get("reason") or "reading-expired"
    rows = [
        {"label": label, "windows": sorted(windows.values(), key=lambda w: -w["used_percent"]), "reason": None}
        for label, windows in merged.items()
    ]
    rows += [
        {"label": label, "windows": [], "reason": reason}
        for label, reason in reasons.items()
        if label not in merged
    ]
    return sorted(rows, key=lambda row: (not row["windows"], -row["windows"][0]["used_percent"] if row["windows"] else 0, row["label"]))


def _write(path: Path, value: dict[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink()


def collect(data_root: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Rebuild the cache. Runs in its own process; see the module docstring."""
    moment = now or datetime.now(UTC)
    path = data_root / CACHE_NAME
    old = _load(path)
    project_ids = [project["project_id"] for project in list_projects(data_root)]
    jobs, done, closing = [], [], []
    disk_headroom = {}
    for project_id in project_ids:
        part = _project(data_root, project_id, moment)
        jobs += part["jobs"]
        done += part["done"]
        closing += part["closing"]
        if part["disk_headroom"].get("state") in {"warn", "refuse"}:
            disk_headroom[project_id] = part["disk_headroom"]
    settings = _load(data_root / SETTINGS_NAME)
    readings = old.get("quota_readings") or []
    value = {
        "schema_version": SCHEMA,
        "generated_at": moment.isoformat(),
        "jobs": jobs,
        "done": done,
        "closing": closing,
        "disk_headroom": disk_headroom,
        "quota_recorded": _recorded_quota(data_root, project_ids),
        "project_names": settings.get("project_names") or {},
        "quota_labels": settings.get("quota_labels") or {},
        "quota_readings": readings,
        "quota_read_at": old.get("quota_read_at"),
    }
    _write(path, value)
    read_at = _time(old.get("quota_read_at"))
    sources = [item for item in settings.get("quota_sources") or [] if isinstance(item, dict) and item.get("label")]
    if read_at is None or (moment - read_at).total_seconds() >= QUOTA_REFRESH_SECONDS:
        # Outside programs can be slow, so the board above is already written.
        before = {item.get("label"): item for item in readings}
        fresh = []
        for source in sources:
            reading = _read_source(source, moment)
            known = before.get(reading["label"])
            # One failed query does not erase a reading that is still valid.
            fresh.append(known if not reading["windows"] and known and known.get("windows") else reading)
        value.update(quota_readings=fresh, quota_read_at=moment.isoformat())
        _write(path, value)
    return value


@contextlib.contextmanager
def _only_one(data_root: Path):
    """Yield True for the one collector that may run; others yield False."""
    with (data_root / f".{CACHE_NAME}.lock").open("a") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
            return
        yield True


def _start(data_root: Path, *, wait: bool) -> None:
    command = [sys.executable, "-m", __name__, "--data-root", str(data_root)]
    package_parent = str(Path(__file__).resolve().parent.parent)
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(filter(None, [package_parent, os.environ.get("PYTHONPATH")])),
    }
    options: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": environment,
        "start_new_session": True,
    }
    process = subprocess.Popen(command, **options)
    # A session lives for days, so reap the collector when it ends.
    reaper = threading.Thread(target=process.wait, name="owner-panel", daemon=True)
    reaper.start()
    deadline = time.monotonic() + (FIRST_BUILD_SECONDS if wait else 0)
    while (
        time.monotonic() < deadline
        and reaper.is_alive()
        and _load(data_root / CACHE_NAME).get("schema_version") != SCHEMA
    ):
        time.sleep(0.1)


def _cached(data_root: Path, now: datetime) -> dict[str, Any]:
    if not data_root.is_dir():
        return {}  # Nothing has been recorded on this machine yet.
    path = data_root / CACHE_NAME
    value = _load(path)
    if value.get("schema_version") != SCHEMA:
        _start(data_root, wait=True)
        value = _load(path)
        if value.get("schema_version") != SCHEMA:
            # An empty page would say that nothing is running.
            raise OSError("the status data could not be prepared; try again later")
        return value
    generated = _time(value.get("generated_at"))
    if generated is None or (now - generated).total_seconds() >= REFRESH_SECONDS:
        _start(data_root, wait=False)
    return value


# --- views --------------------------------------------------------------------


def _link(base: str | None, project_id: str, kind: str = "", key: str = "") -> str | None:
    if not base:
        return None
    tail = f"/{kind}/{quote(key, safe='')}" if kind and key else f"/{kind}" if kind else ""
    return f"{base.rstrip('/')}/#/projects/{quote(project_id, safe='')}{tail}"


def _base_url(data_root: Path) -> str | None:
    try:
        return web_server_info.current_url(data_root)
    except (OSError, ValueError):
        return None


def _questions(data_root: Path, base: str | None) -> list[dict[str, Any]]:
    rows = []
    for project in list_projects(data_root):
        project_id = project["project_id"]
        try:
            found = owner_questions.list_questions_readonly(data_root, project_id=project_id)
        except (OSError, ValueError):
            continue
        for item in found:
            options = [str(option) for option in item.get("options") or []]
            rows.append(
                {
                    "question_id": item["question_id"],
                    "project_id": project_id,
                    "task_id": item.get("task_id"),
                    "question": item["question"],
                    "answer_label": item.get("answer_label"),
                    "options": options,
                    "recommended": item.get("recommended")
                    or next((option for option in options if _RECOMMENDED.search(option)), None),
                    "expires_at": item.get("expires_at"),
                    "images": [
                        {key: image.get(key) for key in ("caption", "option")}
                        for image in item.get("images") or []
                    ],
                    "board_url": _link(base, project_id, "questions"),
                }
            )
    return sorted(rows, key=lambda row: str(row["expires_at"] or ""))


def _language(value: dict[str, Any]) -> str | None:
    """The language most of the shown work is written in; None leaves it to the host."""
    words = [row["question"] for row in value["questions"]]
    words += [job["title"] for key in ("stuck", "running") for job in value[key]]
    return "zh" if words and sum(bool(_HAN.search(word)) for word in words) * 2 >= len(words) else None


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def home(
    data_root: Path | None = None,
    *,
    project_id: str | None = None,
    timezone: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Everything the panel shows first, for all projects unless one is named."""
    root = Path(data_root) if data_root is not None else default_data_root()
    if project_id and project_id not in {project["project_id"] for project in list_projects(root)}:
        raise ValueError(f"unknown project_id {project_id!r}")
    moment = now or datetime.now(UTC)
    cached = _cached(root, moment)
    base = _base_url(root)
    try:
        zone = ZoneInfo(timezone) if timezone else datetime.now().astimezone().tzinfo
    except (ValueError, OSError, KeyError):
        zone = UTC
    today = moment.astimezone(zone).date()
    jobs = [
        {**job, "board_url": _link(base, job["project_id"], "jobs", job["job_id"])}
        for job in cached.get("jobs") or []
    ]
    done = [
        item
        for item in cached.get("done") or []
        if (at := _time(item.get("at"))) and at.astimezone(zone).date() == today
    ]
    running = [job for job in jobs if not job["stuck"]]
    value = {
        "schema_version": SCHEMA,
        "generated_at": cached.get("generated_at"),
        "refresh_seconds": REFRESH_SECONDS,
        "board_url": base,
        "project_names": cached.get("project_names") or {},
        "questions": _questions(root, base),
        "stuck": sorted((job for job in jobs if job["stuck"]), key=lambda job: -job["silent_seconds"]),
        "running": sorted(running, key=lambda job: str(job["started_at"] or ""), reverse=True),
        "done_today": sorted(done, key=lambda item: item["at"], reverse=True),
        "closing": [item for item in sorted(cached.get("closing") or [], key=lambda row: row["at"], reverse=True)
                    if (at := _time(item.get("at"))) and at.astimezone(zone).date() == today],
        "disk_headroom": cached.get("disk_headroom") or {},
        "quota": merge_quota(
            cached.get("quota_recorded") or [],
            cached.get("quota_readings") or [],
            cached.get("quota_labels") or {},
            moment,
        ),
    }
    if project_id:
        for key in ("questions", "stuck", "running", "done_today", "closing"):
            value[key] = [row for row in value[key] if row["project_id"] == project_id]
        value["disk_headroom"] = (
            {project_id: value["disk_headroom"][project_id]}
            if project_id in value["disk_headroom"]
            else {}
        )
    value["counts"] = {key: len(value[key]) for key in ("questions", "stuck", "running", "done_today")}
    value["language"] = _language(value)
    # Questions are never dropped before anything else has been.
    for key in ("closing", "done_today", "running", "stuck", "quota", "questions"):
        while value[key] and _size(value) > MAX_HOME_BYTES:
            del value[key][-max(1, len(value[key]) // 10) :]
    return value


def job(job_id: str, data_root: Path | None = None) -> dict[str, Any]:
    """One running job with its latest remarks, newest first."""
    root = Path(data_root) if data_root is not None else default_data_root()
    row = next((item for item in _load(root / CACHE_NAME).get("jobs") or [] if item["job_id"] == job_id), None)
    if row is None:
        raise ValueError("job is not running")
    log = project_data_dir(root, row["project_id"]) / "worker-jobs" / job_id / "output.jsonl"
    return {
        **row,
        "steps": progress(log),
        "board_url": _link(_base_url(root), row["project_id"], "jobs", job_id),
    }


def data(
    arguments: dict[str, Any], project_id: str | None = None, data_root: Path | None = None
) -> dict[str, Any]:
    view = arguments.get("view") or "home"
    if view == "home":
        return home(data_root, project_id=project_id, timezone=arguments.get("timezone"))
    if view == "job":
        return job(str(arguments.get("job_id") or ""), data_root)
    if view == "image":
        return owner_questions.read_image(
            data_root,
            project_id=str(project_id or ""),
            question_id=str(arguments.get("question_id") or ""),
            index=arguments.get("image_index"),
        )
    raise ValueError("view must be home, job, or image")


def summary(value: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """The text and the few fields a model receives. Together at most 2 KB."""
    counts = value["counts"]
    lines = [
        f"Waiting for the owner: {counts['questions']}. Possibly stuck: {counts['stuck']}. "
        f"Running: {counts['running']}. Finished today: {counts['done_today']}."
    ]
    if value["questions"]:
        lines.append(f"First question expires {str(value['questions'][0]['expires_at'])[:16]}Z.")
    lines += [f"Question ({row['project_id']}): {row['question'][:70]}" for row in value["questions"][:3]]
    lines += [
        f"Stuck ({row['project_id']}): {row['title'][:50]}, "
        + ("no process" if row["stuck"] == "no-process" else f"no output for {row['silent_seconds'] // 60} min")
        for row in value["stuck"][:3]
    ]
    high = [
        f"{row['label']} {window['used_percent']:g}%"
        for row in value["quota"]
        for window in row["windows"][:1]
        if window["used_percent"] >= 90
    ]
    if high:
        lines.append("Quota nearly used: " + ", ".join(high[:5]) + ".")
    if value["board_url"]:
        lines.append(f"Board: {value['board_url']}")
    # The page shows these when it cannot fetch its own data.
    structured = {
        "schema_version": SCHEMA,
        "generated_at": value["generated_at"],
        "counts": counts,
        "board_url": value["board_url"],
        "language": value["language"],
    }
    while len(lines) > 1 and _size({"t": "\n".join(lines), "s": structured}) > MAX_SUMMARY_BYTES - 128:
        lines.pop(-2)
    return "\n".join(lines), structured


def text_view(value: dict[str, Any], *, only: str | None = None, max_bytes: int = 3000) -> str:
    """The owner's questions as text, for a client that cannot show the panel.

    The model relays it; the owner answers in chat or on the owner channel.
    """
    rows = [row for row in value["questions"] if only is None or row["question_id"] == only]
    lines = []
    for number, row in enumerate(rows, 1):
        lines.append(f"{number}. [{row['project_id']}] {row['question_id']}: {row['question'][:300]}")
        if row["options"]:
            marked = [f"{option} (recommended)" if option == row.get("recommended") else option for option in row["options"]]
            lines.append("   Options: " + " / ".join(marked))
        if row["images"]:
            lines.append(f"   {len(row['images'])} picture(s): sent with the question on the owner channel")
        if row.get("board_url"):
            lines.append(f"   Board: {row['board_url']}")
    others = len(value["questions"]) - len(rows)
    if only and others > 0:
        lines.append(f"{others} other question(s) wait for the owner.")
    lines.append(
        "This client cannot show the owner panel: relay the questions above to the owner in your reply. "
        "When the owner answers in chat, record it with continuity_ask_owner(question_id, answer, answered_by=owner)."
    )
    text = "\n".join(lines)
    while len(text.encode()) > max_bytes and len(lines) > 2:
        lines.pop(-2)
        text = "\n".join(lines)
    return text.encode()[:max_bytes].decode("utf-8", "ignore")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Rebuild the owner panel cache once.")
    parser.add_argument("--data-root", type=Path, default=None)
    root = parser.parse_args(argv).data_root or default_data_root()
    with _only_one(root) as mine:
        if mine:
            collect(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
