"""Bounded style anchors for a task prompt: recent history and a nearby module.

The prompt already carries retrieval routes. This module adds what a person
would read before editing: what changed around the target files recently, and
which neighbouring module looks closest in name, size and imports. It runs at
most one Git process and never loads the code index.
"""

from __future__ import annotations

import difflib
import re
import subprocess
from pathlib import Path

MAX_BYTES = 600
MAX_COMMITS = 5
MAX_ANCHORS = 2
SUBJECT_LIMIT = 60

_PATH = re.compile(
    r"[A-Za-z0-9_][A-Za-z0-9_./-]*\."
    r"(?:py|pyi|md|toml|json|ya?ml|txt|sh|js|jsx|ts|tsx|css|html|c|h|cc|cpp|hpp|rs|go|sql)"
)
_IMPORT = re.compile(
    r"^(?:from\s+([.\w]+)\s+import\b|import\s+([.\w, ]+))", re.MULTILINE
)
_INSTRUCTION = (
    "Match these anchors' naming, error handling and comment density; "
    "reuse existing helpers before adding new ones."
)


def _relative_path(value):
    """A repository-relative file path, or None for anything else."""
    if not isinstance(value, str):
        return None
    token = value.strip().strip("`'\"(),;:")
    if token.startswith("./"):
        token = token[2:]
    if not token or token.startswith(("http://", "https://")):
        return None
    if _PATH.fullmatch(token) is None:
        return None
    path = Path(token)
    if path.is_absolute() or ".." in path.parts:
        return None
    return path.as_posix()


def _named_in_body(body):
    found = []
    for match in _PATH.finditer(body or ""):
        path = _relative_path(match.group(0))
        if path and path not in found:
            found.append(path)
    return found


def _target_files(root, allowed_files, body, code_context):
    """Card-declared files first, then body paths, then retrieval routes."""
    declared = [value for value in allowed_files or [] if isinstance(value, str)]
    references = []
    if isinstance(code_context, dict):
        references = [
            reference.get("path")
            for reference in code_context.get("references") or []
            if isinstance(reference, dict)
        ]

    def existing(values):
        found = []
        for value in values:
            path = _relative_path(value)
            if path is None or path in found:
                continue
            try:
                if not (Path(root) / path).is_file():
                    continue
            except OSError:
                continue
            found.append(path)
        return found

    for candidates in (declared, _named_in_body(body), references):
        found = existing(candidates)
        if found:
            return found[:6]
    return []


def _recent_commits(root, paths):
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "log",
                "-n",
                str(MAX_COMMITS),
                "--format=%h %s",
                "--",
                *paths,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _import_names(path):
    """Top-level import roots from the head of a module; enough to compare."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            head = stream.read(20000)
    except OSError:
        return set()
    names = set()
    for module, plain in _IMPORT.findall(head):
        if module:
            names.add(module.lstrip(".") or "relative")
            continue
        for part in plain.split(","):
            name = part.strip().split(" as ")[0].strip().split(".")[0]
            if name:
                names.add(name)
    return names


def _neighbour(root, target):
    """The closest sibling by name, size and imports, with a one-line reason."""
    path = Path(root) / target
    try:
        candidates = sorted(
            item
            for item in path.parent.iterdir()
            if item.is_file() and item.suffix == path.suffix and item.name != path.name
        )
    except OSError:
        return None
    if not candidates:
        return None
    try:
        target_size = path.stat().st_size
    except OSError:
        return None
    target_imports = _import_names(path)
    ranked = []
    for item in candidates[:200]:
        try:
            size = item.stat().st_size
        except OSError:
            continue
        if target_size <= 0 or size <= 0:
            size_ratio = 0.0
        else:
            size_ratio = min(size, target_size) / max(size, target_size)
        name_ratio = difflib.SequenceMatcher(None, path.stem, item.stem).ratio()
        ranked.append((0.6 * name_ratio + 0.4 * size_ratio, name_ratio, size_ratio, item))
    ranked.sort(key=lambda row: (-row[0], row[3].name))
    best = None
    for _prescore, name_ratio, size_ratio, item in ranked[:5]:
        imports = _import_names(item)
        union = target_imports | imports
        overlap = len(target_imports & imports) / len(union) if union else 0.0
        score = 0.4 * name_ratio + 0.25 * size_ratio + 0.35 * overlap
        if best is None or score > best[0]:
            best = (score, name_ratio, size_ratio, overlap, item)
    if best is None:
        return None
    score, name_ratio, size_ratio, overlap, item = best
    reason = (
        f"same directory; name {name_ratio:.1f}, size {size_ratio:.1f}, "
        f"{overlap:.1f} import overlap"
    )
    return {
        "path": item.relative_to(Path(root)).as_posix(),
        "reason": reason,
        "score": round(score, 3),
    }


def _clip(commit, limit):
    commit_id, separator, subject = commit.partition(" ")
    if not separator or len(subject) <= limit:
        return commit
    return commit_id + " " + subject[: limit - 3].rstrip() + "..."


def _compose(commits, neighbours, *, keep, anchors, clip):
    lines = ["Style anchors:"]
    shown = commits[:keep]
    if shown:
        if clip:
            shown = [_clip(commit, SUBJECT_LIMIT) for commit in shown]
        lines.append("Recent: " + "; ".join(shown))
    for item in neighbours[:anchors]:
        lines.append("Nearby: " + item["path"] + " (" + item["reason"] + ")")
    lines.append(_INSTRUCTION)
    return "\n".join(lines)


def anchors(root, *, allowed_files=(), body="", code_context=None, limit=MAX_BYTES):
    """Recent commits and a nearby module for the card's likely files.

    A checkout with no reachable Git history yields no block: the convention
    starts from the recent log, so there is nothing to anchor against.
    """
    empty = {"text": "", "files": [], "commits": [], "anchors": [], "bytes": 0}
    targets = _target_files(root, allowed_files, body, code_context)
    if not targets:
        return empty
    commits = _recent_commits(root, targets)
    if not commits:
        return {**empty, "files": targets}
    neighbours = []
    seen = set()
    for target in targets:
        if len(neighbours) >= MAX_ANCHORS:
            break
        found = _neighbour(root, target)
        if found and found["path"] not in seen:
            seen.add(found["path"])
            neighbours.append(found)
    for keep in range(len(commits), -1, -1):
        for extra in range(len(neighbours), -1, -1):
            if keep == 0 and extra == 0:
                continue
            for clip in (False, True):
                text = _compose(
                    commits, neighbours, keep=keep, anchors=extra, clip=clip
                )
                size = len(text.encode("utf-8"))
                if size <= limit:
                    return {
                        "text": text,
                        "files": targets,
                        "commits": commits[:keep],
                        "anchors": neighbours[:extra],
                        "bytes": size,
                    }
    return empty
