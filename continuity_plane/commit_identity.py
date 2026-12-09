"""The project's commit identity, and keeping worker commits under it.

A worker may commit as someone else: an adapter that runs the agent on another
host or account commits with that account's Git configuration, and the commits
come back under a stranger's name. Continuity therefore

- sets the identity for every worker it starts (GIT_AUTHOR_*/GIT_COMMITTER_*,
  and `{git_author_name}`/`{git_author_email}` for adapter commands that must
  forward it themselves), and
- after a job, re-creates the commits that job made under another identity,
  keeping each tree, message and date. Only commits that exist nowhere but on
  the card branch are touched: a commit reachable from any other branch,
  remote-tracking branch or tag (a collaborator's work the worker pulled in)
  is never changed. A commit's committer decides: a foreign committer becomes
  the project identity, and the author changes only when it is that same
  foreign identity, so a cherry-picked or rebased commit keeps its author.

The identity is the project's `commit_identity` context setting
("Name <email>"), else `user.name`/`user.email` of the project checkout.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

_IDENTITY = re.compile(r"^\s*(?P<name>[^<>]+?)\s*<(?P<email>[^<>\s]+)>\s*$")
MAX_REWRITE = 200


def parse(value: str) -> dict[str, str]:
    match = _IDENTITY.match(value or "")
    if not match:
        raise ValueError('commit identity must look like "Name <email>"')
    return {"name": match["name"], "email": match["email"]}


def _git(root, *args, env=None, input_text=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60, check=False, env=env, input=input_text,
    )


def _setting_path(data_root, project_id: str) -> Path:
    from .collaboration_registry import default_data_root, project_data_dir

    return project_data_dir(Path(data_root or default_data_root()), project_id) / "commit-identity.json"


def _settings(data_root, project_id: str) -> dict[str, Any]:
    import json

    try:
        value = json.loads(_setting_path(data_root, project_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def configured_identity(data_root, project_id: str) -> str | None:
    return _settings(data_root, project_id).get("identity")


def aliases(data_root, project_id: str) -> list[str]:
    """Other identities of the same person; their commits are kept as they are."""
    return list(_settings(data_root, project_id).get("aliases") or [])


def allowed(data_root, project_id: str) -> set[tuple[str, str]]:
    identity = expected(data_root, project_id)
    found = {(identity["name"], identity["email"])} if identity else set()
    for alias in aliases(data_root, project_id):
        try:
            parsed = parse(alias)
        except ValueError:
            continue
        found.add((parsed["name"], parsed["email"]))
    return found


def _write_settings(data_root, project_id: str, record: dict[str, Any]) -> None:
    from datetime import UTC, datetime

    from .collaboration_registry import _atomic_write

    path = _setting_path(data_root, project_id)
    if not record.get("identity") and not record.get("aliases"):
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(path, {**record, "updated_at": datetime.now(UTC).isoformat()})


def set_alias(data_root, project_id: str, value: str, *, remove: bool = False) -> dict[str, Any]:
    parsed = parse(value)
    text = f"{parsed['name']} <{parsed['email']}>"
    record = _settings(data_root, project_id)
    current = [a for a in record.get("aliases") or [] if a != text]
    record["aliases"] = current if remove else [*current, text]
    _write_settings(data_root, project_id, record)
    return {"project_id": project_id, "aliases": record["aliases"]}


def set_identity(data_root, project_id: str, value: str | None) -> dict[str, Any]:
    """Record (or clear with None) the project's commit identity."""
    record = _settings(data_root, project_id)
    if value is None:
        record.pop("identity", None)
    else:
        parsed = parse(value)
        record["identity"] = f"{parsed['name']} <{parsed['email']}>"
    _write_settings(data_root, project_id, record)
    return {"project_id": project_id, "identity": record.get("identity"), "aliases": record.get("aliases") or []}


def expected(data_root, project_id: str) -> dict[str, str] | None:
    """The identity worker commits must carry, or None when none is known."""
    from .collaboration_registry import default_data_root, list_projects

    data = Path(data_root or default_data_root())
    configured = configured_identity(data, project_id)
    if configured:
        try:
            return parse(configured)
        except ValueError:
            return None
    project = next((p for p in list_projects(data) if p["project_id"] == project_id), None)
    root = (project or {}).get("control_root")
    if not root:
        return None
    name = _git(root, "config", "user.name").stdout.strip()
    email = _git(root, "config", "user.email").stdout.strip()
    return {"name": name, "email": email} if name and email else None


def environment(identity: dict[str, str] | None) -> dict[str, str]:
    """Environment that makes Git commit as `identity`, whatever the local config says."""
    if not identity:
        return {}
    return {
        "GIT_AUTHOR_NAME": identity["name"],
        "GIT_AUTHOR_EMAIL": identity["email"],
        "GIT_COMMITTER_NAME": identity["name"],
        "GIT_COMMITTER_EMAIL": identity["email"],
        "CONTINUITY_COMMIT_IDENTITY": f"{identity['name']} <{identity['email']}>",
    }


def _commits(root, base: str, head: str) -> list[dict[str, Any]]:
    """base..head oldest first, with parents and both identities."""
    out = _git(
        root, "log", "--reverse", "--topo-order",
        "--format=%H%x1f%P%x1f%an%x1f%ae%x1f%cn%x1f%ce", f"{base}..{head}",
    )
    if out.returncode != 0:
        raise ValueError(out.stderr.strip()[:300] or "git log failed")
    rows = []
    for line in out.stdout.splitlines():
        sha, parents, an, ae, cn, ce = line.split("\x1f")
        rows.append({"sha": sha, "parents": parents.split(), "author": (an, ae), "committer": (cn, ce)})
    return rows


def _own_commits(root, branch: str, base: str, head: str) -> set[str]:
    """Commits in base..head that no other branch, remote-tracking branch or tag reaches."""
    refs = _git(root, "for-each-ref", "--format=%(refname) %(objectname)",
                "refs/heads", "refs/remotes", "refs/tags")
    if refs.returncode != 0:
        raise ValueError(refs.stderr.strip()[:300] or "git for-each-ref failed")
    others = []
    for line in refs.stdout.splitlines():
        name, _, _sha = line.partition(" ")
        if name and name != f"refs/heads/{branch}":
            others.append(name)
    listing = _git(root, "rev-list", "--stdin",
                   input_text="\n".join([head, f"^{base}", *(f"^{name}" for name in others)]) + "\n")
    if listing.returncode != 0:
        raise ValueError(listing.stderr.strip()[:300] or "git rev-list failed")
    return set(listing.stdout.split())


def _raw_commit(root, sha: str) -> tuple[dict[str, str], str]:
    """Header fields and the exact message of one commit."""
    raw = subprocess.run(
        ["git", "-C", str(root), "cat-file", "commit", sha],
        capture_output=True, timeout=60, check=True,
    ).stdout.decode("utf-8", "surrogateescape")
    header, _, message = raw.partition("\n\n")
    fields: dict[str, str] = {}
    for line in header.splitlines():
        if line.startswith(" "):
            continue  # continuation of a signature block; signatures are dropped
        key, _, value = line.partition(" ")
        fields.setdefault(key, value)
    return fields, message


def _date(stamp: str) -> str:
    # "Name <email> 1733712345 +0800" -> "1733712345 +0800"
    return " ".join(stamp.rsplit(" ", 2)[-2:])


def rewrite(root, branch: str, base: str, head: str, identity: dict[str, str],
            keep: set[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Re-create base..head under `identity` where it differs; same trees, messages and dates.

    Moves `branch` from head to the new tip only if it still points at head,
    so a branch that moved meanwhile is left untouched.
    """
    rows = _commits(root, base, head)
    want = (identity["name"], identity["email"])
    ok = {want, *(keep or set())}
    own = _own_commits(root, branch, base, head)
    shared = [row for row in rows if row["sha"] not in own]
    rows = [row for row in rows if row["sha"] in own]
    changed = [row for row in rows if row["committer"] not in ok]
    if not changed:
        left = sum(1 for row in shared if row["committer"] not in ok)
        return {
            "status": "clean",
            "commits": len(rows) + len(shared),
            "shared": len(shared),
            # Foreign commits other refs already have are left alone; say so.
            **({"foreign_on_other_refs": left} if left else {}),
        }
    if len(rows) > MAX_REWRITE:
        return {"status": "skipped", "reason": f"more than {MAX_REWRITE} commits", "foreign": len(changed)}
    if any(len(row["parents"]) > 1 for row in rows):
        return {"status": "skipped", "reason": "the range contains merge commits", "foreign": len(changed)}
    mapping: dict[str, str] = {}
    for row in rows:
        fields, message = _raw_commit(root, row["sha"])
        parents = [mapping.get(parent, parent) for parent in row["parents"]]
        foreign = row["committer"] not in ok
        if not foreign and parents == row["parents"]:
            mapping[row["sha"]] = row["sha"]
            continue
        committer = want if foreign else row["committer"]
        author = want if foreign and row["author"] == row["committer"] else row["author"]
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": author[0], "GIT_AUTHOR_EMAIL": author[1],
            "GIT_AUTHOR_DATE": _date(fields["author"]),
            "GIT_COMMITTER_NAME": committer[0], "GIT_COMMITTER_EMAIL": committer[1],
            "GIT_COMMITTER_DATE": _date(fields["committer"]),
        }
        args = ["commit-tree", fields["tree"]]
        for parent in parents:
            args += ["-p", parent]
        made = _git(root, *args, env=env, input_text=message)
        if made.returncode != 0:
            raise ValueError(f"commit-tree failed: {made.stderr.strip()[:300]}")
        new = made.stdout.strip()
        if _git(root, "rev-parse", f"{new}^{{tree}}").stdout.strip() != fields["tree"]:
            raise ValueError("rewritten commit has a different tree")
        mapping[row["sha"]] = new
    tip = mapping[head] if head in mapping else head
    moved = _git(root, "update-ref", "-m", "continuity: commit identity", f"refs/heads/{branch}", tip, head)
    if moved.returncode != 0:
        return {"status": "skipped", "reason": f"branch {branch} moved during the rewrite", "foreign": len(changed)}
    return {
        "status": "rewritten",
        "branch": branch,
        "old_head": head,
        "new_head": tip,
        "rewritten": len(changed),
        "shared": len(shared),
        "identities": sorted({f"{r['committer'][0]} <{r['committer'][1]}>" for r in changed}),
        "mapping": {old: new for old, new in mapping.items() if old != new},
    }


def audit(root, identity: dict[str, str], refs: list[str] | None = None, limit: int = 200,
          keep: set[tuple[str, str]] | None = None) -> list[dict[str, str]]:
    """Commits on local branches (or `refs`) that carry another identity."""
    want = (identity["name"], identity["email"])
    ok = {want, *(keep or set())}
    out = _git(
        root, "log", *(refs or ["--branches"]), f"-n{limit * 20}",
        "--format=%H%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%s",
    )
    found = []
    for line in out.stdout.splitlines():
        sha, an, ae, cn, ce, subject = line.split("\x1f", 5)
        if (cn, ce) not in ok:
            found.append({"sha": sha, "author": f"{an} <{ae}>", "committer": f"{cn} <{ce}>", "subject": subject[:120]})
            if len(found) >= limit:
                break
    for row in found:
        contains = _git(root, "branch", "--contains", row["sha"], "--format=%(refname:short)").stdout.split()
        row["branches"] = contains[:10]
        # A collaborator's pushed commit also has a foreign committer; only an
        # unpublished one can be fixed without rewriting shared history.
        remote = _git(root, "branch", "-r", "--contains", row["sha"], "--format=%(refname:short)").stdout.split()
        row["published"] = bool(remote)
    found.sort(key=lambda row: row["published"])
    return found


def command(args) -> int:
    import json

    from .collaboration_registry import default_data_root, list_projects

    data = Path(args.data_root or default_data_root())
    if args.identity_action == "set":
        value = set_identity(data, args.project_id, None if args.clear else args.value)
    elif args.identity_action == "alias":
        value = set_alias(data, args.project_id, args.value, remove=args.remove)
    else:
        identity = expected(data, args.project_id)
        value = {"project_id": args.project_id, "identity": identity,
                 "aliases": aliases(data, args.project_id),
                 "source": "setting" if configured_identity(data, args.project_id) else "git config"}
        if args.identity_action == "audit":
            if identity is None:
                raise ValueError("no commit identity is known; set one with identity set")
            project = next(p for p in list_projects(data) if p["project_id"] == args.project_id)
            rows = audit(project["control_root"], identity, refs=args.ref or None, limit=args.limit,
                         keep=allowed(data, args.project_id))
            value["foreign"] = rows
            value["fix"] = (
                "On a branch only you use: git rebase <base> --exec 'git commit --amend --no-edit --reset-author' "
                "with this identity configured, then force-push if it was pushed. Rewriting a shared branch "
                "such as main changes history for everyone who has it."
            )
    print(json.dumps(value, ensure_ascii=False, indent=2))
    return 1 if args.identity_action == "audit" and value.get("foreign") else 0


def register_cli(commands) -> None:
    parser = commands.add_parser("identity", help="the commit identity worker commits must carry")
    sub = parser.add_subparsers(dest="identity_action", required=True)
    for action in ("show", "set", "alias", "audit"):
        leaf = sub.add_parser(action)
        leaf.add_argument("--project-id", required=True)
        leaf.add_argument("--data-root", default=None)
        leaf.set_defaults(handler=command)
        if action == "set":
            group = leaf.add_mutually_exclusive_group(required=True)
            group.add_argument("--value", help='"Name <email>"')
            group.add_argument("--clear", action="store_true", help="fall back to git config of the project checkout")
        if action == "alias":
            leaf.add_argument("--value", required=True, help='another identity of the same person, "Name <email>"')
            leaf.add_argument("--remove", action="store_true")
        if action == "audit":
            leaf.add_argument("--ref", action="append", help="refs to scan (default: all local branches)")
            leaf.add_argument("--limit", type=int, default=50)

