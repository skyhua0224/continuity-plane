"""Provider-neutral execution on a configured SSH host.

The adapter contains routing metadata only. Provider authentication remains on
that host; worktree transport uses temporary Git bundles, never a copied .git.
"""
from __future__ import annotations

import inspect
import json
import os
import re
import shlex
import socket
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

_ALLOWED_ENV = {"CLAUDE_CONFIG_DIR", "CODEX_HOME", "HOME", "PATH", "XDG_CONFIG_HOME"}
_NAMESPACE = "refs/continuity/execution-host"


def validate(value):
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("execution-host must be an object")
    target = value.get("ssh_target")
    if not isinstance(target, str) or not target.strip() or any(c in target for c in "\n\r"):
        raise ValueError("execution-host ssh_target must be a nonempty safe string")
    env = value.get("config_env", {})
    if not isinstance(env, dict) or any(
        k not in _ALLOWED_ENV or not isinstance(v, str) for k, v in env.items()
    ):
        raise ValueError("execution-host config_env contains an unsupported variable")
    forward = value.get("env_forward", [])
    if not isinstance(forward, list) or any(v not in _ALLOWED_ENV for v in forward):
        raise ValueError("execution-host env_forward contains an unsupported variable")
    mapping = value.get("path_map", {})
    if not isinstance(mapping, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in mapping.items()
    ):
        raise ValueError("execution-host path_map must map local paths to remote paths")
    return {
        "ssh_target": target.strip(),
        "config_env": dict(env),
        "path_map": dict(mapping),
        "env_forward": list(forward),
    }


def remote_path(host, local_path):
    path = str(Path(local_path).resolve())
    for local, remote in sorted(
        host.get("path_map", {}).items(), key=lambda item: len(item[0]), reverse=True
    ):
        prefix = str(Path(local).resolve())
        if path == prefix or path.startswith(prefix + os.sep):
            return remote.rstrip("/") + path[len(prefix) :]
    return path


def remote_pid_path(host, local_worktree, job_id):
    safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in job_id)
    return remote_path(host, local_worktree).rstrip("/") + f"/.continuity-remote-{safe}.pid"


def command(host, argv, *, cwd=None, env=None, pid_file=None):
    """Return an ssh argv preserving provider stdout/stderr and exit status."""
    host = validate(host)
    if not argv or any(not isinstance(v, str) for v in argv):
        raise ValueError("execution-host command requires argv")
    parts = []
    if cwd:
        parts += ["cd", shlex.quote(remote_path(host, cwd)), "&&"]
    merged = dict(host.get("config_env", {}))
    for name in host.get("env_forward", []):
        if env and name in env:
            merged[name] = env[name]
    command_text = " ".join(shlex.quote(v) for v in argv)
    if merged:
        command_text = "env " + " ".join(
            f"{k}={shlex.quote(v)}" for k, v in merged.items()
        ) + " " + command_text
    if pid_file:
        command_text = (
            "sh -c "
            + shlex.quote(f"echo $$ > {shlex.quote(pid_file)}; exec {command_text}")
        )
    parts.append(command_text)
    return ["ssh", host["ssh_target"], "--", " ".join(parts)]


def preview(host):
    host = validate(host)
    return {
        "execution_host": {
            "ssh_target": host["ssh_target"],
            "path_map": host["path_map"],
            "env_forward": host["env_forward"],
        }
    }


def run(host, argv, *, cwd=None, env=None, pid_file=None, **kwargs):
    return subprocess.Popen(command(host, argv, cwd=cwd, env=env, pid_file=pid_file), **kwargs)


def _ssh(host, argv, *, input=None, timeout=60, cwd=None):
    return subprocess.run(
        command(host, argv, cwd=cwd), input=input, capture_output=True, timeout=timeout, check=False
    )


def _checkout_agent(proc_root="/proc", sys_root="/sys", seconds=30, move_seconds=5, remove_seconds=300):
    """Run in isolated Python on the execution host, without a Continuity install."""
    import hashlib
    import json
    import os
    import re
    import select
    import signal
    import subprocess
    import sys
    import time
    from pathlib import Path

    for name in [key for key in os.environ if key.startswith("GIT_")]:
        del os.environ[name]
    os.environ.update(LC_ALL="C", GIT_OPTIONAL_LOCKS="0", GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    options = ("-c", "core.fsmonitor=false", "-c", "status.showUntrackedFiles=all")
    IGNORED_OWN_COMMS = {b"systemd", b"(sd-pam)", b"sshd-session", b"fusermount3", b"sftp-server", b"ssh-agent", b"sshd"}
    unreadable, ignored_own = set(), set()
    home = Path.home().resolve()

    def guard(*_):
        if select.select([sys.stdin], [], [], 0)[0]:
            raise ConnectionError("execution host disconnected")
        if time.monotonic() >= deadline:
            raise TimeoutError("checkout deadline exceeded")

    def run(*args, quiet=False, timeout=15):
        guard()
        result = subprocess.run(args, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
        if result.returncode or (result.stderr and not quiet):
            raise ValueError(result.stderr.decode(errors="replace")[:300] or f"{args[0]} failed")
        return result.stdout.decode()

    def idle(path):
        filesystem, *identity = run("findmnt", "-no", "FSTYPE,UUID", "-T", str(path)).split()
        if filesystem == "btrfs":
            if len(identity) != 1 or (Path(sys_root) / "fs/btrfs" / identity[0] / "exclusive_operation").read_text().strip() != "none":
                raise ValueError("btrfs balance or unknown exclusive operation")

    def unclaimed(path, claims):
        for claim in claims:
            other = Path(claim).resolve()
            if other.is_relative_to(path) or (path.is_relative_to(other) and not home.is_relative_to(other)):
                raise ValueError("open card, active job or reservation")

    def identity(admin):
        # Names are used again, and a checkout made again within a second has the same HEAD log. The time that
        # file was written, in nanoseconds, tells the two apart; moving a worktree does not touch it.
        log = Path(admin) / "logs/HEAD"
        return hashlib.sha256(b"%d\0" % log.stat().st_mtime_ns + log.read_bytes()).hexdigest()

    def owned(path, admin, log):
        link = path / ".git"
        if link.is_symlink() or not link.is_file() or link.read_bytes().rstrip(b"\n") != os.fsencode(f"gitdir: {admin}"):
            reply["foreign"] = True
            raise ValueError(f".git does not name the recorded administrative directory {admin}")
        try:
            same = identity(admin) == log
        except OSError:
            same = False
        if not same:
            reply["foreign"] = True
            raise ValueError("not the recorded checkout: its HEAD log is gone or different")

    def register(path, common, admin, log):
        # What git writes after its rename. `git worktree repair` would also rewrite the repository's other checkouts.
        owned(path, admin, log)
        record = Path(admin) / "gitdir"
        if record.parent.parent != Path(common) / "worktrees" or record.is_symlink() or not record.is_file():
            raise ValueError("worktree registration mismatch")
        if record.read_bytes() != (line := os.fsencode(f"{path}/.git\n")):
            new = record.with_name("gitdir.continuity")
            new.write_bytes(line)
            os.replace(new, record)

    def move(source, target, common, claims):
        unclaimed(source, claims)
        target.parent.mkdir(exist_ok=True)
        if target.parent.resolve() != target.parent or os.path.lexists(target):
            raise ValueError(f"destination is not free: {target}")
        run("git", *options, "--git-dir", common, "worktree", "move", str(source), str(target), quiet=True, timeout=move_seconds)

    def delete(path, common, admin, log):
        # Only the exact recorded directory, reached through no symlink.
        if path.parent.name != ".continuity-removing" or path.resolve() != path:
            raise ValueError("not a removal directory")
        if path.exists():
            idle(path)
        if os.path.lexists(path / ".git"):
            owned(path, admin, log)
        low = ("ionice", "-c3", "nice")
        worktree = ("git", *options, "--git-dir", common, "worktree")
        if path.is_dir() and not os.path.lexists(path / ".git"):
            run(*low, "rm", "-rf", "--one-file-system", "--", str(path), timeout=remove_seconds)
        if "worktree " + str(path) in run(*worktree, "list", "--porcelain").split("\n"):
            if os.path.lexists(path / ".git"):
                owned(path, admin, log)  # again: the last thing before the forced removal
            run(*low, *worktree, "remove", "--force", str(path), quiet=True, timeout=remove_seconds)
        elif os.path.lexists(path):
            raise ValueError("directory left without registration")

    def check(path, claims, outputs, sizes):
        def git(*args):
            return run("git", "-C", str(path), *options, *args).rstrip("\n")

        unclaimed(path, claims)
        if path.resolve(strict=True) != path or not (path / ".git").is_file() or (path / ".git").is_symlink():
            raise ValueError("not a linked worktree or symlink")
        admin, common = map(Path, git("rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir").splitlines())
        if (admin.parent != common / "worktrees" or admin.resolve() != admin
                or (admin / "gitdir").read_text(encoding="utf-8").rstrip("\n") != str(path / ".git")
                or git("rev-parse", "--show-toplevel") != str(path)):
            raise ValueError("worktree registration mismatch")
        markers = {"locked", "BISECT_START", "MERGE_HEAD", "REBASE_HEAD", "rebase-apply", "rebase-merge", "sequencer", "CHERRY_PICK_HEAD", "REVERT_HEAD"}
        if (any(item.name in markers or item.name.endswith(".lock") for root in (admin, common) for item in root.iterdir())
                or any((common / "refs").rglob("*.lock"))):
            raise ValueError("locked or operation in progress")
        if git("for-each-ref", "refs/stash", "refs/worktree", "refs/bisect", "refs/rewritten"):
            raise ValueError("shared stash or private worktree refs")
        for row in git("ls-files", "-v", "--stage", "-z").split("\0"):
            if row and not row.startswith("H "):
                raise ValueError("unmerged or unchecked index entries")
        head = git("rev-parse", "--verify", "HEAD^{commit}")
        commits = set()
        reflog = (admin / "logs/HEAD").read_bytes()
        for line in reflog.splitlines():
            old, new, _ = line.split(b" ", 2)
            for value in (old, new):
                if len(value) != len(head) or not re.fullmatch(b"[0-9a-f]+", value):
                    raise ValueError("invalid HEAD reflog")
                if int(value, 16):
                    commits.add(value.decode())
        if head not in commits:
            raise ValueError("incomplete HEAD reflog")
        required = {head}
        for sha in commits - {head}:
            if not git("for-each-ref", "--count=1", "--contains", sha, "refs/heads"):
                parents, subject = git("show", "-s", "--format=%P%x00%s", sha).split("\0")
                snapshot = re.fullmatch(r"cc1 snapshot \d{14}-\d+", subject) and len(parents.split()) == 1
                required.add(parents if snapshot else sha)
        idle(path)
        if "hidepid=" in (Path(proc_root) / "mounts").read_text(encoding="utf-8"):
            raise ValueError("process visibility restricted")
        denied = False
        for proc in Path(proc_root).iterdir():
            if not proc.name.isdecimal():
                continue
            try:
                try:
                    if Path(os.readlink(proc / "cwd")).is_relative_to(path):
                        raise ValueError("process cwd inside checkout")
                except PermissionError:
                    uid = re.search(rb"^Uid:\s+(\d+)\s+(\d+)", (proc / "status").read_bytes(), re.M)
                    if uid and os.getuid() not in map(int, uid.groups()):
                        unreadable.add(proc.name)
                        continue
                    try:
                        comm = (proc / "comm").read_bytes().removesuffix(b"\n")
                    except (FileNotFoundError, PermissionError):
                        proc.stat()
                        comm = b""
                    if uid and comm in IGNORED_OWN_COMMS:
                        ignored_own.add(proc.name)
                    else:
                        denied = True
            except FileNotFoundError:
                continue
        if denied:
            raise ValueError("unreadable process cwd for own uid")
        caches = {"__pycache__", ".ruff_cache", ".pytest_cache", ".mypy_cache", "node_modules"}
        status = git("status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none", "--ignored=matching")
        for entry in filter(None, status.split("\0")):
            if not entry.startswith("!! "):
                raise ValueError("dirty or untracked")
            parts = entry[3:].split("/")[:-1]
            if not any(part in caches or part.endswith(".egg-info") for part in parts) and not (parts and parts[0] in outputs):
                raise ValueError("unknown ignored file: " + entry[3:])
        reply.update(common=str(common), admin=str(admin), log=identity(admin), commits=[head] + sorted(required - {head}),
                     state=hashlib.sha256(reflog + b"\0" + os.fsencode(status)).hexdigest())
        if sizes:
            try:
                reply["size_bytes"] = int(run("du", "-sk", "--", str(path)).split()[0]) * 1024
            except (TimeoutError, subprocess.TimeoutExpired):
                signal.setitimer(signal.ITIMER_REAL, 0)  # A slow du only costs the size.

    signal.signal(signal.SIGALRM, guard)
    for line in sys.stdin:
        request = json.loads(line)
        operation, path = request["op"], Path(request["path"])
        reply = {}
        deadline = time.monotonic() + {"move": move_seconds, "delete": remove_seconds}.get(operation, seconds)
        signal.setitimer(signal.ITIMER_REAL, .1, .1)
        try:
            try:
                if operation == "move":
                    move(path, Path(request["to"]), request["common"], request.get("claims", ()))
                    reply["moved"] = True
                elif operation == "delete":
                    delete(path, request["common"], request.get("admin"), request.get("log"))
                else:
                    try:
                        os.lstat(path)
                    except FileNotFoundError:
                        reply["absent"] = True
                    else:
                        if repair := request.get("repair"):  # A move cut between rename and registration.
                            register(path, repair, request.get("admin"), request.get("log"))
                        if operation == "inspect":
                            check(path, request.get("claims", ()), request["outputs"], request.get("sizes"))
            except subprocess.TimeoutExpired as exc:
                reply.update(reason=f"{exc.cmd[0]} timed out", timed_out=True)
            except TimeoutError as exc:
                reply.update(reason=str(exc), timed_out=True, deadline=True)
        except ConnectionError as exc:
            reply["error"] = str(exc)
        except (ValueError, OSError) as exc:
            reply["reason"] = str(exc)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        reply.update(unreadable_other_processes=len(unreadable), ignored_unreadable_own_processes=len(ignored_own))
        print(json.dumps(reply), flush=True)
        if "error" in reply:
            return


@contextmanager
def checkout_session(target):
    if not re.fullmatch(r"[\w.][\w.@:-]*", target):
        raise ValueError("invalid execution host")
    script = inspect.getsource(_checkout_agent) + "\n_checkout_agent()"
    argv = command({"ssh_target": target}, ["python3", "-I", "-c", script])
    argv[1:1] = ["-oBatchMode=yes", "-oConnectTimeout=10", "-T"]
    client, peer = socket.socketpair()
    with client, peer, client.makefile("rb") as replies, subprocess.Popen(argv, stdin=peer, stdout=peer) as remote:
        peer.close()

        def request(path, outputs=(), op="inspect", timeout=45, **fields):
            client.settimeout(timeout)
            client.sendall((json.dumps(dict(fields, op=op, path=path, outputs=outputs)) + "\n").encode())
            reply = json.loads(replies.readline() or b'{}')
            if not reply or "error" in reply:
                raise ConnectionError(reply.get("error", "execution host disconnected"))
            return reply

        try:
            yield request
            client.shutdown(socket.SHUT_WR)
            if remote.wait(timeout=10):
                raise ConnectionError("execution host session failed")
        finally:
            if remote.poll() is None:
                remote.kill()


def _git(checkout, *args, input=None, timeout=60):
    return subprocess.run(
        ["git", "-C", str(checkout), *args],
        input=input,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _tree(checkout):
    index = tempfile.NamedTemporaryFile(prefix="continuity-index-", delete=False)
    index.close()
    index_path = Path(index.name)
    try:
        original = _git(checkout, "rev-parse", "--path-format=absolute", "--git-path", "index")
        if original.returncode == 0 and original.stdout.strip():
            try:
                index_path.write_bytes(Path(original.stdout.decode().strip()).read_bytes())
            except OSError:
                pass
        env = {**os.environ, "GIT_INDEX_FILE": str(index_path)}
        added = subprocess.run(["git", "-C", str(checkout), "add", "-A"], env=env, capture_output=True, check=False)
        if added.returncode:
            raise ValueError(added.stderr.decode(errors="replace")[:300])
        tree = subprocess.run(["git", "-C", str(checkout), "write-tree"], env=env, capture_output=True, check=True)
        return tree.stdout.strip().decode()
    finally:
        index_path.unlink(missing_ok=True)


def _snapshot(checkout, job_id):
    base = _git(checkout, "rev-parse", "HEAD").stdout.decode().strip()
    tree = _tree(checkout)
    commit = _git(checkout, "commit-tree", tree, "-p", base, "-m", f"execution host snapshot {job_id}")
    if commit.returncode:
        raise ValueError(commit.stderr.decode(errors="replace")[:300])
    snap = commit.stdout.decode().strip()
    namespace = f"{_NAMESPACE}/{job_id}"
    for name, value in (("base", base), ("snapshot", snap)):
        ref = f"{namespace}/{name}"
        updated = _git(checkout, "update-ref", ref, value)
        if updated.returncode:
            raise ValueError(updated.stderr.decode(errors="replace")[:300])
    return {"base": base, "snapshot": snap, "tree": tree, "namespace": namespace}


def _upload_bundle(host, checkout, refs, remote_file):
    refs = (refs,) if isinstance(refs, str) else tuple(refs)
    with tempfile.NamedTemporaryFile(prefix="continuity-bundle-", suffix=".bundle") as bundle:
        made = _git(checkout, "bundle", "create", bundle.name, *refs)
        if made.returncode:
            raise ValueError(made.stderr.decode(errors="replace")[:300])
        data = Path(bundle.name).read_bytes()
        result = _ssh(host, ["sh", "-c", f"umask 077; mkdir -p {shlex.quote(str(Path(remote_file).parent))}; cat > {shlex.quote(remote_file)}"], input=data)
        if result.returncode:
            raise ConnectionError(result.stderr.decode(errors="replace")[:300] or "execution host bundle upload failed")


def _remote_setup(host, worktree, session):
    base_ref = f"{session['namespace']}/base"
    snap_ref = f"{session['namespace']}/snapshot"
    bundle = worktree.rstrip("/") + ".continuity.bundle"
    script = (
        f"set -eu; mkdir -p {shlex.quote(str(Path(worktree).parent))}; "
        f"if [ ! -d {shlex.quote(worktree + '/.git')} ]; then git init -q {shlex.quote(worktree)}; fi; "
        f"git -C {shlex.quote(worktree)} fetch -q {shlex.quote(bundle)} "
        f"{shlex.quote(base_ref)}:{shlex.quote(base_ref)} {shlex.quote(snap_ref)}:{shlex.quote(snap_ref)}; "
        f"git -C {shlex.quote(worktree)} checkout -q -f {shlex.quote(snap_ref)}; "
        f"git -C {shlex.quote(worktree)} clean -q -fd; "
        # HEAD sits on the real base; local uncommitted work stays uncommitted.
        f"git -C {shlex.quote(worktree)} reset -q --mixed {shlex.quote(base_ref)}; "
        f"rm -f {shlex.quote(bundle)}"
    )
    result = _ssh(host, ["sh", "-c", script])
    if result.returncode:
        raise ConnectionError(result.stderr.decode(errors="replace")[:500] or "execution host worktree setup failed")


def prepare(host, checkout, job_id):
    """Snapshot local changes and materialize them in the remote mirror."""
    host = validate(host)
    checkout = str(Path(checkout).resolve())
    session = _snapshot(checkout, job_id)
    remote = remote_path(host, checkout)
    bundle = remote.rstrip("/") + ".continuity.bundle"
    try:
        _upload_bundle(
            host,
            checkout,
            [session["namespace"] + "/base", session["namespace"] + "/snapshot"],
            bundle,
        )
        _remote_setup(host, remote, session)
    except Exception:
        cleanup(host, checkout, session)
        raise
    session.update({"checkout": checkout, "remote_worktree": remote, "pid_file": remote_pid_path(host, checkout, job_id)})
    return session


def _remote_patch(host, worktree):
    script = (
        f"set -eu; cd {shlex.quote(worktree)}; git add -A; "
        "git diff --cached --binary HEAD; git reset -q"
    )
    result = _ssh(host, ["sh", "-c", script])
    if result.returncode:
        raise ConnectionError(result.stderr.decode(errors="replace")[:500] or "execution host result read failed")
    return result.stdout


def fetch_back(host, session):
    """Fetch the remote result and replay its uncommitted binary patch safely."""
    checkout = session["checkout"]
    remote = session["remote_worktree"]
    namespace = session["namespace"]
    out_ref = f"{namespace}/out"
    remote_bundle = remote.rstrip("/") + ".continuity.out.bundle"
    result = {"status": "ok", "remote_worktree": remote, "result_ref": out_ref, "notes": []}
    try:
        made = _ssh(host, ["sh", "-c", f"git -C {shlex.quote(remote)} bundle create {shlex.quote(remote_bundle)} HEAD"])
        if made.returncode:
            raise ConnectionError(made.stderr.decode(errors="replace")[:500] or "execution host result bundle failed")
        bundle = _ssh(host, ["cat", remote_bundle])
        if bundle.returncode:
            raise ConnectionError(bundle.stderr.decode(errors="replace")[:500] or "execution host result download failed")
        with tempfile.NamedTemporaryFile(prefix="continuity-result-", suffix=".bundle") as local:
            local.write(bundle.stdout)
            local.flush()
            fetched = _git(
                checkout,
                "fetch",
                local.name,
                f"HEAD:{out_ref}",
            )
            if fetched.returncode:
                raise ValueError(fetched.stderr.decode(errors="replace")[:500])
        current = _git(checkout, "rev-parse", "HEAD").stdout.decode().strip()
        result_head = _git(checkout, "rev-parse", out_ref).stdout.decode().strip()
        result["result_commit"] = result_head
        # The remote working tree holds the local uncommitted work plus the
        # worker's own edits; read it before touching the local checkout.
        patch = _remote_patch(host, remote)
        unchanged_since_snapshot = _tree(checkout) == session.get("tree")
        if current != session["base"]:
            result["branch_action"] = "local-head-moved"
            result["status"] = "partial"
            result["notes"].append(f"local HEAD moved; result remains at {result_head}")
        elif not unchanged_since_snapshot:
            result["status"] = "partial"
            result["notes"].append("local uncommitted work changed during the run; refused to overwrite it")
        if patch and result["status"] == "partial":
            result["notes"].append("uncommitted remote changes were not replayed")
        if result["status"] == "ok":
            saved = None
            if patch:
                git_dir = _git(checkout, "rev-parse", "--path-format=absolute", "--git-dir").stdout.decode().strip()
                saved = Path(git_dir) / f"continuity-{namespace.rsplit('/', 1)[-1]}.patch"
                saved.write_bytes(patch)
            # Local uncommitted work is part of the snapshot, so the remote
            # result (commits plus patch) carries it back.
            _git(checkout, "reset", "-q", "--hard", "HEAD")
            _git(checkout, "clean", "-q", "-fd")
            if result_head != current:
                merged = _git(checkout, "merge", "--ff-only", result_head)
                if merged.returncode:
                    result["status"] = "partial"
                    result["notes"].append("result ref was fetched but fast-forward was refused")
                else:
                    result["branch_action"] = "fast-forwarded"
            if patch:
                applied = _git(checkout, "apply", "--binary", str(saved))
                if applied.returncode:
                    result["status"] = "partial"
                    result["notes"].append(f"remote uncommitted changes could not be applied; patch kept at {saved}")
                else:
                    result["uncommitted_action"] = "replayed"
                    saved.unlink(missing_ok=True)
    except (ConnectionError, OSError, ValueError, subprocess.SubprocessError) as exc:
        result["status"] = "failed"
        result["notes"].append(str(exc)[:500])
    finally:
        cleanup(host, checkout, session, out=True)
    return result


def cleanup(host, checkout, session, *, out=False):
    namespace = session.get("namespace")
    refs = [f"{namespace}/base", f"{namespace}/snapshot"]
    if out:
        refs.append(f"{namespace}/out")
    for ref in refs:
        _git(checkout, "update-ref", "-d", ref)
    remote = session.get("remote_worktree")
    if remote:
        files = [remote.rstrip("/") + ".continuity.bundle", remote.rstrip("/") + ".continuity.out.bundle", session.get("pid_file", "")]
        script = " ".join(f"rm -f {shlex.quote(path)}" for path in files if path)
        _ssh(host, ["sh", "-c", script])


def stop(host, pid_file):
    """Terminate the remote process group recorded by the command wrapper."""
    result = _ssh(host, ["sh", "-c", f"pid=$(cat {shlex.quote(pid_file)} 2>/dev/null || true); if [ -n \"$pid\" ]; then kill -TERM -- -\"$pid\" 2>/dev/null || kill -TERM \"$pid\" 2>/dev/null || true; fi"], timeout=15)
    return result.returncode == 0


def remote_pid(host, pid_file):
    result = _ssh(host, ["cat", pid_file], timeout=5)
    if result.returncode:
        return None
    try:
        return int(result.stdout.decode().strip())
    except ValueError:
        return None


def quota_probe(host, profile, *, cwd=None):
    """Read provider quota using the execution host's login/profile."""
    provider = profile.get("provider")
    executable = profile.get("executable") or ("agy" if provider == "antigravity" else "codex")
    if provider == "antigravity":
        argv = [executable, "-p", "/usage", "--output-format", "json"]
        result = _ssh(host, argv, cwd=cwd)
    elif provider == "codex":
        argv = [executable, "app-server"]
        payload = b'{"jsonrpc":"2.0","id":0,"method":"initialize","params":{"clientInfo":{"name":"continuity-quota","version":"1"},"capabilities":{}}}\n{"jsonrpc":"2.0","method":"initialized"}\n{"jsonrpc":"2.0","id":1,"method":"account/rateLimits/read","params":{}}\n'
        result = _ssh(host, argv, input=payload, cwd=cwd)
    else:
        return {"status": "unsupported", "provider": provider}
    if result.returncode:
        return {"status": "failed", "provider": provider, "return_code": result.returncode, "reason": result.stderr.decode(errors="replace")[:300]}
    return {"status": "ok", "provider": provider, "stdout": result.stdout.decode(errors="replace")[-65536:]}
