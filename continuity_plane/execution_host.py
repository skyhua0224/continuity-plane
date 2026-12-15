"""Provider-neutral execution on a configured SSH host.

The adapter contains routing metadata only. Provider authentication remains on
that host; worktree transport uses temporary Git bundles, never a copied .git.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import tempfile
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
