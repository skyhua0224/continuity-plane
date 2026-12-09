"""Which delivered rules, documents, skills and Continuity tools ended jobs opened.

Evidence is the reads summary each job stores next to its usage
(job_trace.reads_summary): the files its commands and its editor opened, the
Continuity MCP calls it made, the skills it loaded and the rule ids its
packet delivered. `continuity rules usage` aggregates them for one
project, so that a rule or a document no worker opens can be found before it
is cut.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from . import job_trace
from .collaboration_registry import default_data_root, list_projects, resolve_project

USAGE_SCHEMA = "context.rule-usage/v1alpha1"
DEFAULT_SINCE = "30d"
# A rule delivered, or a document available, to this many jobs without one
# read is flagged.
NEVER_OPENED_MIN_JOBS = 20
# Rows kept per section and files a rule row names; the rest is counted.
ROW_LIMIT = 100
NAMES_LIMIT = 4
WALK_LIMIT = 50000
DOCUMENT_LIMIT = 2000
SKILL_LIMIT = 500
_SKIP = {
    ".git", ".venv", "venv", "node_modules", "__pycache__", ".tox", ".mypy_cache",
    ".ruff_cache", ".pytest_cache", ".cache",
}
# Build output at the root repeats the sources it was built from.
_ROOT_SKIP = {"build", "dist", "out", "target", ".worktrees"}
# A word with a path separator (a file, or a directory written with one),
# the four rulebook files, or prose such as A/B: what is a file is decided after.
_REFERENCE = re.compile(
    r"(?<![A-Za-z0-9_.~!$&-])"
    r"(?:[A-Za-z]:|~|\.{1,2})?[/\\]?[A-Za-z0-9_.@+-]+[/\\][A-Za-z0-9_.@+-]+"
    r"(?:[/\\][A-Za-z0-9_.@+-]+)*[/\\]?"
    r"|(?<![A-Za-z0-9_.~/\\-])[A-Za-z0-9_.@+-]+[/\\](?![A-Za-z0-9_.@+-])"
    r"|(?<![A-Za-z0-9_.-])(?:AGENTS|CLAUDE|MASTER|STATUS)\.md"
)


def checkout_documents(root):
    """The rulebook files, text documents under docs/ and skills a checkout holds.

    Returns (documents, skills): the repository-relative paths of each
    document, and per skill the path of its SKILL.md, named by the directory
    that holds it. VCS and cache directories are not walked.
    """
    documents: dict[str, bool] = {}
    skills: dict[str, str] = {}
    visited = 0
    root = Path(root)
    for directory, names, files in os.walk(root, followlinks=False):
        skipped = _SKIP | (_ROOT_SKIP if Path(directory) == root else set())
        names[:] = sorted(name for name in names if name not in skipped)
        visited += len(names) + len(files)
        if visited > WALK_LIMIT:
            names.clear()  # bounded: the directories seen so far are enough
        base = Path(directory).relative_to(root).as_posix()
        base = "" if base == "." else base + "/"
        for name in sorted(files):
            path = base + name
            skill = job_trace.skill_name(path)
            if skill and len(skills) < SKILL_LIMIT:
                skills.setdefault(skill, path)
            elif len(documents) < DOCUMENT_LIMIT and job_trace.is_governance(path):
                documents[path] = True
    return documents, skills


def _history(root, paths):
    """When each path entered and left the repository: [added, removed].

    Both are committer times of the newest add and delete of the path; None
    when git cannot say, in which case every job could open it.
    """
    if not paths or root is None:
        return {}
    try:
        done = subprocess.run(
            [
                "git", "-C", str(root), "log", "--diff-filter=AD", "--format=%ct",
                "--name-status", "--", *(":(literal)" + path for path in paths),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if done.returncode != 0:
        return {}
    times: dict[str, list[int | None]] = {}
    stamp = None
    for line in done.stdout.splitlines():
        status, _, names = line.partition("\t")
        if status in ("A", "D") and names:
            # The log runs newest first: the first event seen for a path stands.
            entry = times.setdefault(names.split("\t")[-1], [None, None])
            if entry == [None, None] and stamp is not None:
                entry[0 if status == "A" else 1] = stamp
        elif line.isdigit():
            stamp = int(line)
    return times


def _moment(value):
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment


def _available(record, times):
    """Whether a job's checkout could hold a path, by when it entered and left."""
    added, removed = times
    if added is None and removed is None:
        return True
    dispatched = _moment(record.get("dispatched_at"))
    if dispatched is None:
        return True
    if added is not None and dispatched.timestamp() < added:
        return False
    return removed is None or dispatched.timestamp() < removed



def rule_references(text, checkout, roots=()):
    """The files and directories a rule names, as the repository names them.

    A word counts when it ends in a file extension or the checkout holds it,
    so that "A/B" in prose is not a path. A path outside every root is kept
    as written, so that a read of it can still be matched.
    """
    found = []
    for word in _REFERENCE.findall(text):
        word = word.rstrip(".,;:").rstrip("/\\")
        if "://" in word or any(mark in word for mark in "*?["):
            continue
        flat = word.replace("\\", "/")
        # Only a relative word can be held by the checkout; an absolute one is
        # looked up on this host, where /var/tmp always exists.
        relative = not flat.startswith(("/", "~")) and not re.match(r"[A-Za-z]:", flat)
        held = checkout is not None and relative and (Path(checkout) / flat).exists()
        if not (held or job_trace.has_extension(word) or flat.lower().rsplit("/", 1)[-1] in job_trace.RULEBOOK):
            continue
        relative = job_trace.repository_path(word, roots)
        found.append(relative if relative is not None else flat)
    return list(dict.fromkeys(found))


def skills_named(text, skills):
    """The known skills a rule names as a word."""
    return [
        skill
        for skill in sorted(skills)
        if re.search(r"(?<![A-Za-z0-9_-])" + re.escape(skill) + r"(?![A-Za-z0-9_-])", text)
    ]


def _inherit_rules(records):
    """Give a resumed job the rules of the job it continues when its own are unknown.

    A resumed job's continuation text carries no rules: its session holds
    those of the card's earlier job, or the updated ones when the digest
    moved, which its prompt then lists. Returns how many jobs were given
    rules this way.
    """
    last = {}
    inherited = 0
    for record in sorted(records, key=lambda record: str(record.get("dispatched_at") or "")):
        reads = record.get("reads")
        if not job_trace.is_reads(reads) or not record.get("task_id"):
            continue
        if reads.get("rules_source"):
            last[record["task_id"]] = reads.get("rules") or []
        elif record["task_id"] in last:
            record["reads"] = {
                **reads,
                "rules": last[record["task_id"]],
                "rules_source": "inherited",
            }
            inherited += 1
    return inherited


def _touched(reads):
    """Each path a job read and every directory above it."""
    touched = set()
    for path in reads.get("paths") or ():
        touched.add(path)
        parts = path.split("/")
        for index in range(1, len(parts)):
            touched.add("/".join(parts[:index]))
    return touched



def aggregate(
    records,
    rules,
    checkout,
    *,
    roots=(),
    min_jobs=NEVER_OPENED_MIN_JOBS,
    since=None,
    rescanned=0,
    project_id=None,
):
    """Rule, document, skill and tool usage over the ended jobs of a window.

    records are those jobs, each with its reads summary or None when none is
    stored; rules are the rows of the rule store; checkout is the project's
    control root, where the documents a job could open are listed. A rule is
    delivered to a job when its id is among the rules the job's packet
    carried, and opened when the job read a file, directory, skill or
    attachment the rule names. A document was available to a job when its
    checkout held it: from its newest add in git to its newest delete, or to
    every job when git cannot say.
    """
    inherited = _inherit_rules(records)
    with_reads = [record for record in records if job_trace.is_reads(record.get("reads"))]
    documents, skills = ({}, {})
    if checkout is not None and Path(checkout).is_dir():
        documents, skills = checkout_documents(checkout)
    seen = []
    for record in with_reads:
        reads = record["reads"]
        paths = set(reads.get("paths") or ())
        seen.append(
            {
                "record": record,
                "rules": [rule for rule in reads.get("rules") or () if isinstance(rule, str)],
                "touched": _touched(reads),
                "attachments": {str(digest).lower() for digest in reads.get("attachments") or ()},
                "skills": set(reads.get("skills") or ()),
                "documents": {
                    path
                    for path in paths
                    if job_trace.is_governance(path) and not job_trace.skill_name(path)
                },
                "tools": reads.get("mcp") if isinstance(reads.get("mcp"), dict) else {},
                "reads": reads,
            }
        )
    known_skills = set(skills)
    for item in seen:
        known_skills.update(item["skills"])
    names: dict[str, list[str]] = {}
    named_skills: dict[str, list[str]] = {}
    digests: dict[str, str | None] = {}
    by_id = {}
    for row in rules:
        rule_id = str(row.get("rule_id") or "")
        if not rule_id:
            continue
        by_id[rule_id] = row
        text = str(row.get("text") or "")
        names[rule_id] = rule_references(text, checkout, roots)
        named_skills[rule_id] = skills_named(text, known_skills)
        attachment = row.get("attachment") if isinstance(row.get("attachment"), dict) else {}
        digests[rule_id] = str(attachment.get("sha256") or "").lower() or None
    delivered, opened = Counter(), Counter()
    for item in seen:
        for rule_id in set(item["rules"]):
            delivered[rule_id] += 1
            if (
                item["touched"].intersection(names.get(rule_id, ()))
                or item["skills"].intersection(named_skills.get(rule_id, ()))
                or digests.get(rule_id) in item["attachments"]
            ):
                opened[rule_id] += 1

    # A rule nobody delivered in the window is listed while it is active, so
    # that a rule kept but never sent is seen next to the ones that were.
    active = {rule_id for rule_id, row in by_id.items() if row.get("status") == "active"}
    rule_rows = []
    for rule_id in sorted(set(delivered) | active, key=lambda rid: (-delivered[rid], rid)):
        named = names.get(rule_id, [])
        digest = digests.get(rule_id)
        counts_open = bool(named or named_skills.get(rule_id) or digest)
        rule_rows.append(
            {
                "rule_id": rule_id,
                "status": (by_id.get(rule_id) or {}).get("status") or "unknown",
                "scope": (by_id.get(rule_id) or {}).get("scope"),
                "delivered": delivered[rule_id],
                "opened": opened[rule_id],
                "names": named[:NAMES_LIMIT],
                **({"attachment": True} if digest else {}),
                "never_opened": bool(
                    counts_open and delivered[rule_id] >= min_jobs and not opened[rule_id]
                ),
            }
        )
    opened_by = Counter()
    for item in seen:
        for path in item["documents"]:
            opened_by[path] += 1
    held = dict(documents)
    for path in opened_by:
        held.setdefault(path, False)  # read in the window, gone from the checkout since
    times = _history(
        checkout, [path for path, there in held.items() if there] + list(skills.values())
    )
    available = len(seen)
    document_rows = []
    for path, there in held.items():
        when = times.get(path, [None, None])
        could = available if when == [None, None] else sum(
            1 for item in seen if _available(item["record"], when)
        )
        document_rows.append(
            {
                "path": path,
                "opened": opened_by[path],
                "available": could,
                "in_checkout": there,
                "never_opened": bool(could >= min_jobs and not opened_by[path]),
            }
        )
    document_rows.sort(key=lambda row: (-row["opened"], -row["available"], row["path"]))
    skill_rows = []
    for name in sorted(known_skills):
        path = skills.get(name)
        when = times.get(path, [None, None])
        could = available if when == [None, None] else sum(
            1 for item in seen if _available(item["record"], when)
        )
        loaded = sum(1 for item in seen if name in item["skills"])
        skill_rows.append(
            {
                "name": name,
                "loaded": loaded,
                "available": could,
                "in_checkout": path is not None,
                "never_opened": bool(could >= min_jobs and not loaded),
            }
        )
    skill_rows.sort(key=lambda row: (-row["loaded"], -row["available"], row["name"]))
    calls, jobs = Counter(), Counter()
    for item in seen:
        for tool, count in item["tools"].items():
            calls[tool] += int(count or 0)
            jobs[tool] += 1
    tool_rows = [
        {"tool": tool, "calls": calls[tool], "jobs": jobs[tool]}
        for tool in sorted(calls, key=lambda tool: (-calls[tool], tool))
    ]

    def total(field):
        return sum(int(item["reads"].get(field) or 0) for item in seen)

    def flagged(rows, key):
        return [row[key] for row in rows if row["never_opened"]][:ROW_LIMIT]

    return {
        "schema_version": USAGE_SCHEMA,
        "project_id": project_id,
        "since": since,
        "min_jobs": min_jobs,
        "rescanned": rescanned,
        "jobs": len(records),
        "jobs_with_reads": len(with_reads),
        "jobs_without_reads": len(records) - len(with_reads),
        "jobs_with_rules": sum(1 for item in seen if item["rules"]),
        "rules_inherited": inherited,
        "file_reads": total("reads"),
        "searches": total("searches"),
        "mcp_calls": total("mcp_calls"),
        "jobs_reading_documents": sum(1 for item in seen if item["documents"]),
        "jobs_loading_skills": sum(1 for item in seen if item["skills"]),
        "rules": rule_rows[:ROW_LIMIT],
        "rules_total": len(rule_rows),
        "documents": document_rows[:ROW_LIMIT],
        "documents_total": len(document_rows),
        "skills": skill_rows[:ROW_LIMIT],
        "skills_total": len(skill_rows),
        "tools": tool_rows[:ROW_LIMIT],
        "tools_total": len(tool_rows),
        "never_opened": {
            "min_jobs": min_jobs,
            "rules": flagged(rule_rows, "rule_id"),
            "documents": flagged(document_rows, "path"),
            "skills": flagged(skill_rows, "name"),
        },
    }


def _listed(names, limit=40):
    """A flagged list for one text line, bounded."""
    names = list(names)
    return ", ".join(names[:limit]) + (f" (+{len(names) - limit} more)" if len(names) > limit else "")


def table(report):
    """Text for rules usage: a header, then rules, documents, skills and tools."""
    flagged = report["never_opened"]
    least = report["min_jobs"]
    lines = [
        f"rule usage project={report['project_id']} since={report['since']}: "
        f"jobs={report['jobs']} with_reads={report['jobs_with_reads']} "
        f"without_reads={report['jobs_without_reads']}"
        + (f" rescanned={report['rescanned']}" if report.get("rescanned") else "")
        + f" | file_reads={report['file_reads']} searches={report['searches']} "
        f"jobs_reading_documents={report['jobs_reading_documents']} "
        f"jobs_with_rules={report['jobs_with_rules']} mcp_calls={report['mcp_calls']}"
    ]
    lines.append(
        "rules: delivered=jobs whose packet carried the rule; "
        "opened=jobs that read a file, skill or attachment it names"
    )
    for row in report["rules"]:
        names = ", ".join(row["names"]) + (" +attachment" if row.get("attachment") else "")
        lines.append(
            f"  {row['rule_id'][:44]:44} {row['delivered']:>7} {row['opened']:>7}  {names[:96]}"
            + ("  NEVER OPENED" if row["never_opened"] else "")
        )
    lines.append(
        f"  {report['rules_total']} rule(s); delivered to at least {least} jobs and never "
        "opened: " + (_listed(flagged["rules"]) or "none")
    )
    lines.append(
        "documents: opened=jobs that read it; available=jobs whose checkout could hold it"
    )
    for row in report["documents"]:
        lines.append(
            f"  {row['path'][:64]:64} {row['opened']:>7} {row['available']:>7}"
            + ("" if row["in_checkout"] else "  (not in checkout)")
            + ("  NEVER OPENED" if row["never_opened"] else "")
        )
    lines.append(
        f"  {report['documents_total']} document(s); available to at least {least} jobs and "
        "never opened: " + (_listed(flagged["documents"]) or "none")
    )
    lines.append("skills: loaded=jobs that loaded it; available=jobs whose checkout could hold it")
    for row in report["skills"]:
        lines.append(
            f"  {row['name'][:44]:44} {row['loaded']:>7} {row['available']:>7}"
            + ("" if row["in_checkout"] else "  (outside the checkout)")
            + ("  NEVER OPENED" if row["never_opened"] else "")
        )
    lines.append(
        f"  {report['skills_total']} skill(s); available to at least {least} jobs and never "
        "loaded: " + (_listed(flagged["skills"]) or "none")
    )
    lines.append("continuity mcp tools: calls, jobs using it")
    for row in report["tools"]:
        lines.append(f"  {row['tool'][:56]:56} {row['calls']:>7} {row['jobs']:>7}")
    if report["jobs_without_reads"]:
        lines.append(
            "jobs without reads ended without an output the trace reads or predate this "
            "record; continuity rules usage --rescan reads their output"
        )
    return "\n".join(lines)


def report(
    data_root,
    *,
    project_id=None,
    root=".",
    since=DEFAULT_SINCE,
    rescan=False,
    min_jobs=NEVER_OPENED_MIN_JOBS,
):
    """Rule, document, skill and tool usage of one project's ended jobs in a window.

    Jobs that store no reads are counted as such; with rescan the output of
    those that store neither usage nor reads is read once and kept on their
    records.
    """
    from .rules_governance import _all_rules
    from .worker_dispatch import _ended_jobs, _usage_cutoff

    if type(min_jobs) is not int or min_jobs < 1:
        raise ValueError("min_jobs must be a positive integer")
    cutoff = _usage_cutoff(since)
    data = Path(data_root or default_data_root())
    if not project_id:
        project_id = (resolve_project(root, data_root) or {}).get("project_id")
    if not project_id:
        raise ValueError("supply a registered project root or project-id")
    registration = next(
        (item for item in list_projects(data) if item["project_id"] == project_id), None
    )
    if registration is None:
        raise ValueError(f"project {project_id} is not registered")
    ended, stored = _ended_jobs(data, project_id, cutoff, rescan)
    records = []
    for item in ended:
        reads = item.get("reads")
        if not job_trace.is_reads(reads):
            reads = stored.get(item.get("job_id"), {}).get("reads")
        records.append({**item, "reads": reads if job_trace.is_reads(reads) else None})
    checkout = registration.get("control_root")
    roots = []
    for root in [checkout, *(registration.get("repository_roots") or [])]:
        if root:
            roots.append(root)
            if os.path.realpath(root) != root:  # a path may be written either way
                roots.append(os.path.realpath(root))
    return aggregate(
        records,
        _all_rules(data, project_id),
        checkout,
        roots=roots,
        min_jobs=min_jobs,
        since=since,
        rescanned=sum(1 for fields in stored.values() if "reads" in fields),
        project_id=project_id,
    )


def command(args):
    from .planning_api import render

    value = report(
        args.data_root,
        project_id=args.project_id,
        root=args.root,
        since=args.since,
        rescan=args.rescan,
        min_jobs=args.min_jobs,
    )
    if args.format == "text":
        print(table(value))
    else:
        print(render(value, format="json", max_output_bytes=args.max_output_bytes))
    return 0

