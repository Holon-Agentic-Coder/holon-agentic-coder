from __future__ import annotations

from collections import defaultdict

from sandbox_executor.flow.host_flow_records import (
    _automatic_merge,
    _renames_between,
    _run_unforged_git,
    _scratch_repository,
    _stored_parents,
)


def _merge_bases(repo_dir: str, one: str, other: str) -> list[str]:
    found = _run_unforged_git(repo_dir, ["merge-base", "--all", one, other], check=False)
    return found.stdout.split() if found.returncode == 0 else []


def _tree_entries(repo_dir: str, ref: str, paths: list[str]) -> dict[str, str]:
    args = ["ls-tree", "-z", "--full-tree", ref, "--", *paths]
    listed = _run_unforged_git(repo_dir, args).stdout
    return {path: entry for entry, _tab, path in (line.partition("\t") for line in listed.split("\0") if line)}


def _differing_from_automatic_merge(
    scratch: str, commit: str, parents: list[str], paths: list[str], attributes_of: str | None = None
) -> set[str]:
    merged = _automatic_merge(scratch, parents, attributes_of)
    # why: without any result nothing shows that the merge was clean
    if merged is None:
        return set(paths)
    tree, conflicted = merged
    automatic, at_commit = _tree_entries(scratch, tree, paths), _tree_entries(scratch, commit, paths)
    return {path for path in paths if path in conflicted or automatic.get(path) != at_commit.get(path)}


def _paths_changed_by(scratch: str, commit: str, own_parents: dict[str, list[str]], paths: list[str]) -> set[str]:
    parents = own_parents[commit]
    if len(parents) == 2:
        differing = _differing_from_automatic_merge(scratch, commit, parents, paths)
        # why: a target branch can have files merged as a union, but the flow could forge attributes in its own commits
        if differing and parents[1] not in own_parents:
            differing &= _differing_from_automatic_merge(scratch, commit, parents, paths, parents[1])
        return differing
    # why: diff-tree ignores the display settings of the repository, and -m lists what differs from any parent
    shown = ["diff-tree", "--root", "-m", "-r", "--no-commit-id", "--name-only", "--no-renames", "-z"]
    listed = _run_unforged_git(scratch, [*shown, commit, "--", *paths]).stdout
    return {path for path in listed.split("\0") if path}


def _earlier_names(scratch: str, parents: list[str]) -> dict[str, set[str]]:
    earlier: dict[str, set[str]] = defaultdict(set)
    if len(parents) != 2:
        return earlier
    steps = [(base, parent) for base in _merge_bases(scratch, *parents) for parent in parents]
    # why: a file added to a directory that the other side renamed moves only in the automatic merge
    if merged := _automatic_merge(scratch, parents):
        steps += [(parent, merged[0]) for parent in parents]
    for old, new in steps:
        for before, after in _renames_between(scratch, old, new):
            earlier[after].add(before)
    return earlier


def _with_earlier_names(names: set[str], earlier: dict[str, set[str]]) -> set[str]:
    found, unvisited = set(names), [*names]
    while unvisited:
        added = earlier.get(unvisited.pop(), set()) - found
        found |= added
        unvisited += added
    return found


def _names_at_commits(
    path: str, parents: dict[str, list[str]], earlier: dict[str, dict[str, set[str]]]
) -> dict[str, set[str]]:
    names: dict[str, set[str]] = defaultdict(lambda: {path})
    # why: after the merge that brought a rename, the old name can belong to another file
    for commit, linked in parents.items():
        before_commit = _with_earlier_names(names[commit], earlier[commit])
        for parent in linked:
            names[parent] |= before_commit
    return names


def _recorded_resolver_edits(repo_dir: str, changed: list[str], recorded: dict[str, set[str]]) -> set[str]:
    with _scratch_repository(repo_dir) as scratch:
        parents = {commit: _stored_parents(scratch, commit) for commit in recorded}
        earlier = {commit: _earlier_names(scratch, linked) for commit, linked in parents.items()}
        names = {path: _names_at_commits(path, parents, earlier) for path in changed}
        # why: a target branch that renames a resolved file leaves only its old name in the record
        edits = {path for path in changed if any(names[path][commit] & recorded[commit] for commit in recorded)}
        for commit, paths in recorded.items():
            if unexplained := sorted(set().union(*(names[edit][commit] for edit in edits)) - paths):
                changed_names = _paths_changed_by(scratch, commit, parents, unexplained)
                edits -= {edit for edit in edits if names[edit][commit] & changed_names}
    return edits
