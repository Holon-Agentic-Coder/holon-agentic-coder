from __future__ import annotations

import contextlib
import glob
import os
import tempfile
from collections.abc import Generator, Mapping

from sandbox_executor.flow.review.background_suite_process import (
    CHECKOUT_DIR_PREFIX,
    CHECKOUT_NAME,
    _remove_record,
    _write_record,
    remove_checkout,
    suite_record_path,
)
from sandbox_executor.git import run_git

_PROJECT_ENVIRONMENT_VARIABLE = "UV_PROJECT_ENVIRONMENT"
_PROJECT_ENVIRONMENT_DIR = ".venv"
_SOURCE_PATH_VARIABLE = "PYTHONPATH"
_SOURCE_ROOTS = ("apps", "*", "src")
_RERUN_RECORD_FILE = "holon-background-rerun.json"


def _rerun_record_path(repo_dir: str) -> str:
    suite_record = suite_record_path(repo_dir)
    return os.path.join(os.path.dirname(suite_record), _RERUN_RECORD_FILE) if suite_record else ""


@contextlib.contextmanager
def _clean_checkout(repo_dir: str, commit: str) -> Generator[str]:
    # why: git and the child process report resolved paths, so a symlinked temporary root must not differ.
    temp_dir = os.path.realpath(tempfile.mkdtemp(prefix=CHECKOUT_DIR_PREFIX))
    checkout = os.path.join(temp_dir, CHECKOUT_NAME)
    record_path = _rerun_record_path(repo_dir)
    try:
        # why: the record names the checkout before it exists, so the next start removes what a killed flow left.
        recorded = bool(record_path) and _write_record(record_path, {"commit": commit, "checkout": checkout})
        # why: the resolver edits the flow worktree meanwhile, so the ids run on the measured commit alone.
        added = recorded and run_git(["worktree", "add", "--detach", checkout, commit], cwd=repo_dir, check=False)
        yield checkout if added and added.returncode == 0 else ""
    finally:
        remove_checkout(repo_dir, checkout)
        _remove_record(record_path)


def _checkout_environment(env: Mapping[str, str], repo_dir: str, checkout: str) -> dict[str, str]:
    overlaid = dict(env)
    # why: the checkout has no project environment of its own, so the runner uses the one of the flow worktree.
    overlaid.setdefault(_PROJECT_ENVIRONMENT_VARIABLE, os.path.join(repo_dir, _PROJECT_ENVIRONMENT_DIR))
    source_roots = sorted(glob.glob(os.path.join(glob.escape(checkout), *_SOURCE_ROOTS)))
    overlaid[_SOURCE_PATH_VARIABLE] = os.pathsep.join(source_roots)
    return overlaid
