import os

import pytest

from tests.hermetic_fixtures import describe_index_changes

HOLON_DIR_NAME = ".holon"

Snapshot = dict[str, tuple[int, int]]


def _raise_walk_error(error: OSError) -> None:
    raise error


def holon_dir_snapshot(root: str, relative_to: str | None = None) -> Snapshot:
    base = relative_to or root
    holon_dir = os.path.join(root, HOLON_DIR_NAME)
    snapshot: Snapshot = {}
    if not os.path.isdir(holon_dir):
        return snapshot
    for dirpath, _dirnames, filenames in os.walk(holon_dir, onerror=_raise_walk_error):
        for name in filenames:
            full = os.path.join(dirpath, name)
            st = os.lstat(full)
            snapshot[os.path.relpath(full, base).replace(os.sep, "/")] = (st.st_size, st.st_mtime_ns)
    return snapshot


def guarded_roots(repo_root: str, invocation_dir: str) -> tuple[str, ...]:
    repo = os.path.realpath(repo_root)
    start = os.path.realpath(invocation_dir)
    if start != repo and os.path.commonpath([repo, start]) == repo:
        return (repo, start)
    return (repo,)


def snapshot_roots(roots: tuple[str, ...]) -> Snapshot:
    combined: Snapshot = {}
    for root in roots:
        combined.update(holon_dir_snapshot(root, relative_to=roots[0]))
    return combined


def holon_dir_failure(changes: list[str], scope: str) -> str:
    return (
        f"{scope} wrote the checkout's .holon/: "
        + ", ".join(changes)
        + " -- pin repo_dir/target_worktree or the working directory to tmp_path to fix this."
    )


def fail_on_holon_dir_changes(roots: tuple[str, ...], before: Snapshot, scope: str) -> None:
    changes = describe_index_changes(before, snapshot_roots(roots))
    if changes:
        pytest.fail(holon_dir_failure(changes, scope), pytrace=False)
