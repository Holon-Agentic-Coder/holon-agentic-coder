from __future__ import annotations

import contextlib
import glob
import os
import tempfile
from collections.abc import Iterator, Mapping

from sandbox_executor.flow.review.background_suite_process import CHECKOUT_DIR_PREFIX, CHECKOUT_NAME, remove_checkout
from sandbox_executor.git import run_git

_PROJECT_ENVIRONMENT_VARIABLE = "UV_PROJECT_ENVIRONMENT"
_PROJECT_ENVIRONMENT_DIR = ".venv"
_SOURCE_PATH_VARIABLE = "PYTHONPATH"
_SOURCE_ROOTS = ("apps", "*", "src")


@contextlib.contextmanager
def _clean_checkout(repo_dir: str, commit: str) -> Iterator[str]:
    # why: git and the child process report resolved paths, so a symlinked temporary root must not differ.
    temp_dir = os.path.realpath(tempfile.mkdtemp(prefix=CHECKOUT_DIR_PREFIX))
    checkout = os.path.join(temp_dir, CHECKOUT_NAME)
    try:
        # why: the resolver edits the flow worktree meanwhile, so the ids run on the measured commit alone.
        added = run_git(["worktree", "add", "--detach", checkout, commit], cwd=repo_dir, check=False)
        yield checkout if added.returncode == 0 else ""
    finally:
        remove_checkout(repo_dir, checkout)


def _checkout_environment(env: Mapping[str, str], repo_dir: str, checkout: str) -> dict[str, str]:
    overlaid = dict(env)
    # why: the checkout has no project environment of its own, so the runner uses the one of the flow worktree.
    overlaid.setdefault(_PROJECT_ENVIRONMENT_VARIABLE, os.path.join(repo_dir, _PROJECT_ENVIRONMENT_DIR))
    source_roots = sorted(glob.glob(os.path.join(glob.escape(checkout), *_SOURCE_ROOTS)))
    overlaid[_SOURCE_PATH_VARIABLE] = os.pathsep.join(source_roots)
    return overlaid
