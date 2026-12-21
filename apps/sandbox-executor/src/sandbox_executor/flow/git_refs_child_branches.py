from __future__ import annotations

import re
from collections.abc import Callable

from sandbox_executor.flow.git_refs_branches import _matches_dispatch_suffix
from sandbox_executor.git import run_git
from sandbox_executor.git_ref_helpers import (
    BRANCH_TIP_SUFFIX,
    LOCAL_HEAD_REF_PREFIX,
    ORIGIN_REF_PREFIX,
    _fetch_refspecs_error,
)


def _default_fetch_branch_prefix(repo_dir: str, prefix: str) -> bool:
    return (
        _fetch_refspecs_error(repo_dir, [f"+{LOCAL_HEAD_REF_PREFIX}{prefix}/*:{ORIGIN_REF_PREFIX}{prefix}/*"]) is None
    )


_fetch_branch_prefix: Callable[[str, str], bool] = _default_fetch_branch_prefix


def _list_child_branches(repo_dir: str, parent_prefix: str, marker: str) -> set[str]:
    pattern = re.compile(rf"^{re.escape(parent_prefix)}/{re.escape(marker)}-\d+-[^/]+{re.escape(BRANCH_TIP_SUFFIX)}$")
    res = run_git(
        ["for-each-ref", "--format=%(refname)", f"{ORIGIN_REF_PREFIX}{parent_prefix}/"],
        cwd=repo_dir,
        check=False,
    )
    stdout = res.stdout if isinstance(res.stdout, str) else ""
    names = (line.strip().removeprefix(ORIGIN_REF_PREFIX) for line in stdout.splitlines())
    return {name for name in names if pattern.match(name)}


def _snapshot_child_branches(repo_dir: str, parent_prefix: str, marker: str) -> set[str] | None:
    if not _fetch_branch_prefix(repo_dir, parent_prefix):
        return None
    return _list_child_branches(repo_dir, parent_prefix, marker)


def _discover_child_branch(
    repo_dir: str,
    parent_prefix: str,
    marker: str,
    before: set[str],
    preferred_suffix: str,
) -> tuple[str | None, str | None]:
    new_branches = sorted(_list_child_branches(repo_dir, parent_prefix, marker) - before)
    if not new_branches:
        return None, None
    matching = [branch for branch in new_branches if _matches_dispatch_suffix(branch, preferred_suffix)]
    if not matching:
        return None, (
            f"new {marker}-branches under {parent_prefix} do not match the dispatched runner/model "
            f"('{preferred_suffix.lstrip('-')}'): {', '.join(new_branches)}; refusing to adopt another run's branch"
        )
    if len(matching) > 1:
        return None, (
            f"ambiguous {marker}-branches under {parent_prefix}: {len(matching)} appeared during dispatch "
            f"({', '.join(matching)}); refusing to guess which one this run produced"
        )
    return matching[0], None
