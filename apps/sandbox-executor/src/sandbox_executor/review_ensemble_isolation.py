from __future__ import annotations

import logging
import os
import shutil
import tempfile
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from sandbox_executor.flow_observability import DEFAULT_LOG_RELPATH
from sandbox_executor.git import run_git
from sandbox_executor.review_request import ReviewRequest
from sandbox_executor.turn_supervision import build_turn_env
from sandbox_executor.turns import TurnResult, TurnRunner, run_turn

__all__ = ["isolated_reviewer", "unlistable_reviewer_root"]

logger = logging.getLogger(__name__)

_ENTER_WITHOUT_LISTING = 0o300
_OWNER_ONLY = 0o700
_COPY_TIMEOUT_SECONDS = 300
_CLONE_REMOTE = "reviewed"
_VENV_VARIABLE = "UV_PROJECT_ENVIRONMENT"
_KEPT_LOG_SUFFIX = ".turns.jsonl"


# why: all reviewers share one uid, so a directory that cannot be listed is what hides the randomly named copies.
@contextmanager
def unlistable_reviewer_root(repo_dir: str) -> Generator[str]:
    root = tempfile.mkdtemp(prefix="holon-reviewers-")
    os.chmod(root, _ENTER_WITHOUT_LISTING)
    try:
        yield root
    finally:
        os.chmod(root, _OWNER_ONLY)
        _append_kept_turn_logs(root, repo_dir)
        shutil.rmtree(root, ignore_errors=True)


@contextmanager
def isolated_reviewer(
    request: ReviewRequest, seams: Mapping[str, Any], root: str
) -> Generator[tuple[ReviewRequest, dict[str, Any]]]:
    private_dir = tempfile.mkdtemp(dir=root)
    tree = os.path.join(private_dir, "tree")
    try:
        _copy_reviewed_commit(request, tree)
        yield replace(request, repo_dir=tree), _private_seams(seams, os.path.join(private_dir, "venv"))
    finally:
        _keep_turn_log(tree, private_dir)
        shutil.rmtree(private_dir, ignore_errors=True)


def _copy_reviewed_commit(request: ReviewRequest, tree: str) -> None:
    source = os.path.abspath(request.repo_dir)
    run_git(
        ["clone", "--quiet", "--shared", "--no-checkout", f"--origin={_CLONE_REMOTE}", source, tree],
        timeout=_COPY_TIMEOUT_SECONDS,
    )
    # why: git refuses to fetch into the branch that is checked out, so the copy is detached before the fetch.
    run_git(["checkout", "--quiet", "--detach", request.head_sha], cwd=tree, timeout=_COPY_TIMEOUT_SECONDS)
    # why: a clone files the source's local branches as remote ones, which could shadow the source's own `origin/*`.
    run_git(["remote", "remove", _CLONE_REMOTE], cwd=tree)
    run_git(
        ["fetch", "--quiet", "--no-tags", source, "+refs/heads/*:refs/heads/*", "+refs/remotes/*:refs/remotes/*"],
        cwd=tree,
        timeout=_COPY_TIMEOUT_SECONDS,
    )
    origin = run_git(["remote", "get-url", "origin"], cwd=source, check=False)
    if origin.returncode == 0:
        run_git(["remote", "add", "origin", origin.stdout.strip()], cwd=tree)


def _private_seams(seams: Mapping[str, Any], venv: str) -> dict[str, Any]:
    private = dict(seams)
    # why: the real path would differ per reviewer and break the shared prompt prefix, or name the shared tree.
    private["template_text"] = private["template_text"].replace("{repo_dir}", ".")
    if _VENV_VARIABLE in os.environ:
        private["turn_runner"] = _with_private_venv(private.get("turn_runner", run_turn), venv)
    return private


# why: concurrent `uv run` calls from different trees would keep re-pointing one shared environment.
def _with_private_venv(turn_runner: TurnRunner, venv: str) -> TurnRunner:
    def run(cmd: list[str], *, env: Mapping[str, str] | None = None, **kwargs: Any) -> TurnResult:
        private_env = build_turn_env(env)
        private_env[_VENV_VARIABLE] = venv
        return turn_runner(cmd, env=private_env, **kwargs)

    return run


# why: the turn log lands in the copy, and flow timing reads it from the reviewed tree after the copy is gone.
def _keep_turn_log(tree: str, private_dir: str) -> None:
    turn_log = os.path.join(tree, DEFAULT_LOG_RELPATH)
    try:
        if os.path.isfile(turn_log):
            os.replace(turn_log, f"{private_dir}{_KEPT_LOG_SUFFIX}")
    except OSError as error:
        logger.warning("Could not keep a reviewer's turn log (%s).", type(error).__name__)


# why: called once every reviewer has returned, so no reviewer in flight can read another's recorded commands.
def _append_kept_turn_logs(root: str, repo_dir: str) -> None:
    destination = os.path.join(repo_dir, DEFAULT_LOG_RELPATH)
    try:
        kept = [entry.path for entry in os.scandir(root) if entry.name.endswith(_KEPT_LOG_SUFFIX)]
        if not kept:
            return
        os.makedirs(os.path.dirname(destination), exist_ok=True)
        with open(destination, "ab") as merged:
            for path in sorted(kept, key=os.path.getmtime):
                with open(path, "rb") as turn_log:
                    shutil.copyfileobj(turn_log, merged)
    except OSError as error:
        logger.warning("Could not merge the reviewers' turn logs (%s).", type(error).__name__)
