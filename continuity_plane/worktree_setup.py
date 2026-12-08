"""One command for a card's branch, worktree and dependencies.

A project declares in ``continuity-worktree.toml`` what a fresh worktree needs:
paths to copy or link from the project checkout (installed dependencies,
build outputs, local configuration) and setup commands to run inside it.
The recipe is read from the integration ref, like the check policy, so a
worker cannot change what runs on the next worktree it is given.

```toml
[worktree]
base = "main"                        # branch new card branches start from
copy = ["node_modules", "apps/*/node_modules", "build/cache"]
link = [".env.local"]
setup = ["pnpm install --offline --frozen-lockfile"]
timeout_seconds = 1200
```
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path, PurePosixPath
from typing import Any

from .collaboration_registry import (
    _load_ledger,
    _record_change,
    default_data_root,
    list_projects,
)

RECIPE_FILE = "continuity-worktree.toml"
MAX_ENTRIES = 64
MAX_SETUP = 16
DEFAULT_TIMEOUT_SECONDS = 1200
MAX_TIMEOUT_SECONDS = 7200
_TAIL_BYTES = 4000


class WorktreeSetupError(ValueError):
    """The worktree could not be created or prepared."""

    def __init__(self, message: str, **details: Any):
        super().__init__(message)
        self.details = details


def _git(root, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=check,
    )


def _relative(value: Any, where: str, errors: list[str]) -> str | None:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{where} must be a non-empty relative path")
        return None
    text = value.strip()
    pure = PurePosixPath(text)
    if pure.is_absolute() or ".." in pure.parts or text.startswith("~"):
        errors.append(f"{where} must stay inside the checkout: {text}")
        return None
    return text


def parse_recipe(text: str) -> tuple[dict[str, Any], list[str]]:
    """Validate recipe TOML; returns (recipe, errors) and never raises."""
    errors: list[str] = []
    recipe: dict[str, Any] = {
        "base": None,
        "copy": [],
        "link": [],
        "setup": [],
        "timeout_seconds": DEFAULT_TIMEOUT_SECONDS,
    }
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return recipe, [f"{RECIPE_FILE} is not valid TOML: {exc}"]
    table = raw.get("worktree")
    if not isinstance(table, dict):
        return recipe, [f"{RECIPE_FILE} needs a [worktree] table"]
    base = table.get("base")
    if base is not None:
        if not isinstance(base, str) or not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", base):
            errors.append("worktree.base must be a branch or ref name")
        else:
            recipe["base"] = base
    for key in ("copy", "link"):
        values = table.get(key) or []
        if not isinstance(values, list):
            errors.append(f"worktree.{key} must be a list of paths")
            continue
        for index, value in enumerate(values[:MAX_ENTRIES]):
            path = _relative(value, f"worktree.{key}[{index}]", errors)
            if path:
                recipe[key].append(path)
        if len(values) > MAX_ENTRIES:
            errors.append(f"at most {MAX_ENTRIES} worktree.{key} entries; the rest are ignored")
    setup = table.get("setup") or []
    if not isinstance(setup, list):
        errors.append("worktree.setup must be a list of commands")
        setup = []
    for index, command in enumerate(setup[:MAX_SETUP]):
        where = f"worktree.setup[{index}]"
        if not isinstance(command, str) or not command.strip() or len(command) > 2048:
            errors.append(f"{where} must be a non-empty command up to 2048 characters")
            continue
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            errors.append(f"{where} is not valid shell quoting: {exc}")
            continue
        if argv:
            recipe["setup"].append(command.strip())
    if len(setup) > MAX_SETUP:
        errors.append(f"at most {MAX_SETUP} setup commands; the rest are ignored")
    timeout = table.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT_SECONDS:
        errors.append(f"worktree.timeout_seconds must be 1-{MAX_TIMEOUT_SECONDS}")
    else:
        recipe["timeout_seconds"] = timeout
    return recipe, errors


def load_recipe(data_root, project_id: str) -> dict[str, Any]:
    """The recipe at the integration ref, with where it came from."""
    from .verification_gate import integration_source

    root, ref = integration_source(data_root, project_id)
    source = {"root": root, "ref": ref, "commit": None, "path": RECIPE_FILE, "present": False}
    empty, _ = parse_recipe("[worktree]\n")
    if not root:
        return {**empty, "source": source, "errors": []}
    commit = _git(root, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip() or None
    source["commit"] = commit
    if not commit:
        return {**empty, "source": source, "errors": [f"{ref} is not available"]}
    shown = _git(root, "show", f"{commit}:{RECIPE_FILE}")
    if shown.returncode != 0:
        return {**empty, "source": source, "errors": []}
    source["present"] = True
    recipe, errors = parse_recipe(shown.stdout)
    return {**recipe, "source": source, "errors": errors}


def _project_checkout(data_root, project_id: str) -> Path:
    registration = next(
        (p for p in list_projects(data_root) if p["project_id"] == project_id), None
    )
    if registration is None:
        raise WorktreeSetupError(
            f"project {project_id} is not registered", failed_gate="project_not_registered"
        )
    root = Path(registration["control_root"])
    top = _git(root, "rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise WorktreeSetupError(
            f"the project checkout {root} is not a Git working tree", failed_gate="not_a_repository"
        )
    return Path(top.stdout.strip())


def _worktrees(source: Path) -> dict[str, Path]:
    """branch name -> checkout path for every worktree of the repository."""
    listing = _git(source, "worktree", "list", "--porcelain").stdout
    found: dict[str, Path] = {}
    path = None
    for line in listing.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
        elif line.startswith("branch refs/heads/") and path is not None:
            found[line[len("branch refs/heads/"):]] = path
    return found


def _safe_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-.") or "worktree"


def _target_path(source: Path, name: str, requested: str | None) -> Path:
    if requested:
        target = Path(requested).expanduser()
        if not target.is_absolute():
            target = (source.parent / target).resolve()
        if target.exists() and any(target.iterdir()):
            raise WorktreeSetupError(f"{target} already exists and is not empty", failed_gate="path_exists")
        return target
    parent = Path(f"{source}.wt")
    for suffix in ("", *(f"-{n}" for n in range(2, 50))):
        target = parent / f"{_safe_name(name)}{suffix}"
        if not target.exists():
            return target
    raise WorktreeSetupError(f"no free worktree path under {parent}", failed_gate="path_exists")


def _copy_tree(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("linux") and shutil.which("cp"):
        # cp -a keeps links, modes and times; --reflink=auto shares blocks on btrfs/xfs.
        result = subprocess.run(
            ["cp", "-a", "--reflink=auto", str(source), str(destination)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        if result.returncode != 0:
            raise OSError(result.stderr.strip() or f"cp failed for {source}")
        return
    if source.is_dir() and not source.is_symlink():
        shutil.copytree(source, destination, symlinks=True)
    else:
        shutil.copy2(source, destination, follow_symlinks=False)


def _expand(source: Path, pattern: str) -> list[str]:
    if any(ch in pattern for ch in "*?["):
        return sorted(
            str(path.relative_to(source)).replace(os.sep, "/")
            for path in source.glob(pattern)
            if ".git" not in path.relative_to(source).parts
        )[:MAX_ENTRIES]
    return [pattern]


def _materialize(source: Path, target: Path, recipe: dict[str, Any]) -> dict[str, list]:
    done: dict[str, list] = {"copied": [], "linked": [], "skipped": []}
    for kind in ("copy", "link"):
        for pattern in recipe[kind]:
            for relative in _expand(source, pattern):
                origin, destination = source / relative, target / relative
                if not origin.exists() and not origin.is_symlink():
                    done["skipped"].append({"path": relative, "reason": "missing in the project checkout"})
                    continue
                if destination.exists() or destination.is_symlink():
                    done["skipped"].append({"path": relative, "reason": "already in the worktree"})
                    continue
                started = time.monotonic()
                try:
                    if kind == "copy":
                        _copy_tree(origin, destination)
                    else:
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination.symlink_to(origin)
                except OSError as exc:
                    raise WorktreeSetupError(
                        f"could not {kind} {relative}: {exc}", failed_gate="materialize"
                    ) from exc
                done["copied" if kind == "copy" else "linked"].append(
                    {"path": relative, "seconds": round(time.monotonic() - started, 3)}
                )
    return done


def _run_setup(target: Path, source: Path, recipe: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    deadline = time.monotonic() + recipe["timeout_seconds"]
    env = {**os.environ, "CONTINUITY_WORKTREE": str(target), "CONTINUITY_WORKTREE_SOURCE": str(source)}
    for command in recipe["setup"]:
        remaining = deadline - time.monotonic()
        started = time.monotonic()
        if remaining <= 0:
            rows.append({"command": command, "status": "timeout", "seconds": 0.0, "output_tail": ""})
            break
        try:
            result = subprocess.run(
                shlex.split(command), cwd=target, env=env, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=remaining, check=False,
            )
            status = "pass" if result.returncode == 0 else "fail"
            output = (result.stdout or "") + (result.stderr or "")
            code = result.returncode
        except subprocess.TimeoutExpired as exc:
            status, code = "timeout", None
            output = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        except OSError as exc:
            status, code, output = "fail", None, str(exc)
        tail = output.encode("utf-8")[-_TAIL_BYTES:].decode("utf-8", "ignore")
        rows.append({"command": command, "status": status, "exit_code": code,
                     "seconds": round(time.monotonic() - started, 3), "output_tail": tail})
        if status != "pass":
            break
    return rows


def planned_path(data_root, project_id: str, task: dict[str, Any]) -> Path:
    """Where `create` would put this card's worktree, without creating anything."""
    source = _project_checkout(Path(data_root or default_data_root()), project_id)
    branch = re.sub(r"^refs/heads/", "", task.get("branch") or "") or task["task_id"]
    checkouts = _worktrees(source)
    if branch in checkouts and checkouts[branch].resolve() != source.resolve():
        return checkouts[branch]
    return _target_path(source, task["task_id"], None)


def create(
    data_root,
    project_id: str,
    *,
    task_id: str | None = None,
    branch: str | None = None,
    base: str | None = None,
    path: str | None = None,
    run_setup: bool = True,
    actor: str | None = None,
) -> dict[str, Any]:
    """Create (or reuse) the worktree for a card or branch and prepare it."""
    data = Path(data_root or default_data_root())
    task = None
    if task_id:
        ledger = _load_ledger(data, project_id)
        task = next((t for t in ledger["tasks"] if t["task_id"] == task_id), None)
        if task is None:
            raise WorktreeSetupError(f"task_id {task_id} does not exist", failed_gate="task_not_found")
        existing = task.get("worktree")
        if existing and Path(existing).is_dir() and _git(existing, "rev-parse", "--git-dir").returncode == 0:
            return {"status": "exists", "project_id": project_id, "task_id": task_id,
                    "worktree": str(existing), "branch": task.get("branch")}
        branch = branch or re.sub(r"^refs/heads/", "", task.get("branch") or "") or task_id
    if not branch:
        raise WorktreeSetupError("pass --task or --branch", failed_gate="invalid_input")
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,200}", branch) or branch.startswith("-"):
        raise WorktreeSetupError(f"invalid branch name: {branch}", failed_gate="invalid_input")
    source = _project_checkout(data, project_id)
    recipe = load_recipe(data, project_id)
    started = time.monotonic()
    checkouts = _worktrees(source)
    status = "created"
    if branch in checkouts and checkouts[branch].resolve() != source.resolve():
        target, status = checkouts[branch], "reused"
    else:
        target = _target_path(source, task_id or branch, path)
        exists = _git(source, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0
        if branch in checkouts:
            # Checked out in the project checkout itself: Git refuses a second
            # checkout, so the card gets a branch of its own from it.
            start, branch = branch, f"{branch}-{_safe_name(task_id or 'wt')}"
            command = ["worktree", "add", "-b", branch, str(target), start]
        elif exists:
            command = ["worktree", "add", str(target), branch]
        else:
            start = base or recipe.get("base")
            if not start:
                from .verification_gate import integration_source

                start = integration_source(data, project_id)[1] or "HEAD"
            command = ["worktree", "add", "-b", branch, str(target), start]
        target.parent.mkdir(parents=True, exist_ok=True)
        result = _git(source, *command)
        if result.returncode != 0:
            raise WorktreeSetupError(
                f"git {' '.join(command)} failed: {result.stderr.strip()[:500]}",
                failed_gate="git_worktree_add",
            )
    value: dict[str, Any] = {
        "status": status,
        "project_id": project_id,
        "task_id": task_id,
        "worktree": str(target),
        "branch": branch,
        "source": str(source),
        "recipe": {k: recipe["source"][k] for k in ("present", "ref", "commit")},
        "recipe_errors": recipe["errors"],
    }
    if status == "created":
        value.update(_materialize(source, target, recipe))
        value["setup"] = _run_setup(target, source, recipe) if run_setup else []
        if any(row["status"] != "pass" for row in value["setup"]):
            value["status"] = "setup-failed"
    value["seconds"] = round(time.monotonic() - started, 3)
    if task is not None:
        from .collaboration_registry import update_task

        update_task(data, project_id=project_id, task_id=task_id, worktree=str(target),
                    branch=branch, actor=actor)
    _record_change(data, project_id, "worktree.created", task_id,
                   worktree=str(target), branch=branch, status=value["status"], actor=actor)
    return value


def render(value: dict[str, Any]) -> str:
    lines = [f"{value['status']}: {value['worktree']} (branch {value.get('branch')})"]
    for row in value.get("copied", []):
        lines.append(f"  copied {row['path']} ({row['seconds']}s)")
    for row in value.get("linked", []):
        lines.append(f"  linked {row['path']}")
    for row in value.get("skipped", []):
        lines.append(f"  skipped {row['path']}: {row['reason']}")
    for row in value.get("setup", []):
        lines.append(f"  setup {row['status']}: {row['command']} ({row['seconds']}s)")
        if row["status"] != "pass" and row.get("output_tail"):
            lines.extend("    " + line for line in row["output_tail"].splitlines()[-15:])
    for error in value.get("recipe_errors", []):
        lines.append(f"  recipe: {error}")
    if value.get("recipe") and not value["recipe"].get("present"):
        lines.append(f"  no {RECIPE_FILE} on the integration ref; nothing copied or set up")
    return "\n".join(lines)


def command(args) -> int:
    import json

    data_root = args.data_root
    project_id = args.project_id
    if args.worktree_action == "recipe":
        value = load_recipe(data_root, project_id)
        print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))
        return 1 if value["errors"] else 0
    try:
        value = create(
            data_root, project_id, task_id=args.task, branch=args.branch, base=args.base,
            path=args.path, run_setup=not args.no_setup,
            actor=args.actor or os.environ.get("CONTINUITY_ASSIGNEE") or None,
        )
    except WorktreeSetupError as exc:
        print(json.dumps({"status": "error", "message": str(exc), **exc.details}, ensure_ascii=False),
              file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(value, ensure_ascii=False, sort_keys=True))
    else:
        print(render(value))
    return 1 if value["status"] == "setup-failed" else 0


def register_cli(commands) -> None:
    parser = commands.add_parser(
        "worktree", help="create a card's branch, worktree and dependencies in one step"
    )
    sub = parser.add_subparsers(dest="worktree_action", required=True)
    create_parser = sub.add_parser("create", help="create or reuse the worktree and run the project recipe")
    create_parser.add_argument("--project-id", required=True)
    create_parser.add_argument("--data-root", default=None)
    target = create_parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--task", default=None, help="card whose branch and worktree to create")
    target.add_argument("--branch", default=None, help="branch to check out without a card")
    create_parser.add_argument("--base", default=None, help="start point for a new branch")
    create_parser.add_argument("--path", default=None, help="worktree directory (default <checkout>.wt/<name>)")
    create_parser.add_argument("--no-setup", action="store_true", help="skip the recipe's setup commands")
    create_parser.add_argument("--actor", default=None)
    create_parser.add_argument("--format", choices=("text", "json"), default="text")
    create_parser.set_defaults(handler=command)
    recipe = sub.add_parser("recipe", help=f"show the {RECIPE_FILE} recipe at the integration ref")
    recipe.add_argument("--project-id", required=True)
    recipe.add_argument("--data-root", default=None)
    recipe.set_defaults(handler=command)
