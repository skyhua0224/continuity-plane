"""Continuity regression tests; explicit package identity for subprocess fixtures."""

import atexit
import os
import tempfile

# An implicit CLI init/hook in a fixture must never mutate the real registry.
# Children inherit the same disposable test root; an explicit copied data root
# supplied by the caller remains supported. No account/profile store is changed.
if not os.environ.get("CONTINUITY_DATA_ROOT"):
    _test_registry = tempfile.TemporaryDirectory(prefix="continuity-test-registry-")
    os.environ["CONTINUITY_DATA_ROOT"] = _test_registry.name
    atexit.register(_test_registry.cleanup)

# Fixtures dispatch real workers, so the disk headroom gate would judge the
# host's free space (a small /tmp refuses every dispatch). Switch it off here;
# tests/test_disk_headroom.py removes this and checks the default limits.
os.environ.setdefault("CONTINUITY_DISK_REFUSE_GIB", "0")
os.environ.setdefault("CONTINUITY_DISK_WARN_GIB", "0")


def allow_any_checkout(data_root, project_id):
    """Opt a fixture project out of the dispatch worktree guard.

    Suites that exercise other dispatch gates run workers in a plain fixture
    directory or in the fixture checkout itself. The guard has its own suite
    (tests/test_dispatch_worktree_guard.py), which never calls this.
    """
    from continuity_plane import project_context

    path = project_context._path(data_root, project_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    document = project_context._load(path)
    document["worker_checkout_guard"] = {"policy": "any-checkout"}
    project_context._atomic_write(path, document)
