from __future__ import annotations

import copy
import logging
import os
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from sandbox_executor import review_isolation_failure as _iso
from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.agent_runner import get_runner
from sandbox_executor.flow_observability import DEFAULT_LOG_RELPATH
from sandbox_executor.review_ensemble_copy import CopyConfig, prepare_reviewer_copy
from sandbox_executor.review_ensemble_types import ReviewerResult
from sandbox_executor.review_request import ReviewRequest
from sandbox_executor.runners import RUNNER_SPECS
from sandbox_executor.runners.spec import ReviewerPrivateState
from sandbox_executor.turn_supervision import build_turn_env
from sandbox_executor.turns import TurnResult, TurnRunner, run_turn

__all__ = [
    "COPY_LOCK_SEAM",
    "COPY_SLEEP_SEAM",
    "COPY_TIMING_CALLBACK_SEAM",
    "concurrent_reviewer_session",
    "has_private_agent_state",
    "isolate_earlier_reviewers",
    "isolated_reviewer",
    "shared_credentials",
    "unlistable_reviewer_root",
]

logger = logging.getLogger(__name__)

_ENTER_WITHOUT_LISTING = 0o300
_OWNER_ONLY = 0o700
_VENV_VARIABLE = "UV_PROJECT_ENVIRONMENT"
_KEPT_LOG_SUFFIX = ".turns.jsonl"
COPY_LOCK_SEAM = "_copy_lock"
COPY_SLEEP_SEAM = "_copy_sleep"
COPY_TIMING_CALLBACK_SEAM = "_copy_timing_callback"
_INTERNAL_COPY_SEAMS = (COPY_LOCK_SEAM, COPY_SLEEP_SEAM, COPY_TIMING_CALLBACK_SEAM)


# why: an agent CLI keeps transcripts in its state directory, so each reviewer gets its own and only the entries that
# why: hold credentials and settings are linked in.
_AGENT_STATES: Mapping[str, ReviewerPrivateState] = {
    spec.agent_id: spec.reviewer_private_state
    for spec in RUNNER_SPECS.values()
    if spec.reviewer_private_state is not None
}


def has_private_agent_state(agent: str) -> bool:
    return normalise_agent_id(agent) in _AGENT_STATES


# why: all reviewers use one set of credential files, so these are written once before the first turn and removed once
# why: after the last one; a reviewer's own runner neither rewrites nor deletes them under the reviewers in flight.
@contextmanager
def shared_credentials(seams: Mapping[str, Any]) -> Generator[dict[str, Any]]:
    runner_factory = seams.get("runner_factory", get_runner)
    lock = threading.Lock()
    prepared: list[Any] = []

    def reviewer_runner(agent: str) -> Any:
        with lock:
            if not prepared:
                prepared.append(runner_factory(agent))
                if hasattr(prepared[0], "resolve_credentials"):
                    prepared[0].resolve_credentials()
        runner = copy.copy(prepared[0])
        vars(runner).update(resolve_credentials=lambda: None, cleanup_ephemeral_credentials=lambda: None)
        return runner

    try:
        yield {**seams, "runner_factory": reviewer_runner}
    finally:
        for runner in prepared:
            if hasattr(runner, "cleanup_ephemeral_credentials"):
                runner.cleanup_ephemeral_credentials()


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
def concurrent_reviewer_session(
    repo_dir: str, seams: Mapping[str, Any], sleep: Callable[[float], None]
) -> Generator[tuple[str, dict[str, Any]]]:
    copy_lock = threading.Lock()
    with unlistable_reviewer_root(repo_dir) as root, shared_credentials(seams) as shared:
        yield root, {**shared, COPY_LOCK_SEAM: copy_lock, COPY_SLEEP_SEAM: sleep}


@contextmanager
def isolated_reviewer(
    request: ReviewRequest, seams: Mapping[str, Any], root: str, agent: str
) -> Generator[tuple[ReviewRequest, dict[str, Any]]]:
    state = _AGENT_STATES.get(normalise_agent_id(agent))
    if state is None:
        raise ValueError(f"runner '{agent}' cannot keep its transcripts private; use a reviewer concurrency of 1")
    private_dir = tempfile.mkdtemp(dir=root)
    tree = os.path.join(private_dir, "tree")
    record_copy = seams.get(COPY_TIMING_CALLBACK_SEAM)
    config = CopyConfig(
        copy_lock=seams.get(COPY_LOCK_SEAM),
        sleep=seams.get(COPY_SLEEP_SEAM) or time.sleep,
    )
    started = time.monotonic()
    try:
        try:
            copy_seconds = prepare_reviewer_copy(request, tree, config=config)
        except (TimeoutError, OSError, RuntimeError, ValueError):
            if record_copy is not None:
                record_copy(round(time.monotonic() - started, 3))
            raise
        if record_copy is not None:
            record_copy(copy_seconds)
        private_seams = {**_private_seams(seams, private_dir, state), "copy_seconds": copy_seconds}
        yield replace(request, repo_dir=tree), private_seams
    finally:
        _keep_turn_log(tree, private_dir)
        shutil.rmtree(private_dir, ignore_errors=True)


def _private_seams(seams: Mapping[str, Any], private_dir: str, state: ReviewerPrivateState) -> dict[str, Any]:
    private = {key: value for key, value in seams.items() if key not in _INTERNAL_COPY_SEAMS}
    # why: the real path would differ per reviewer and break the shared prompt prefix, or name the shared tree.
    private["template_text"] = private["template_text"].replace("{repo_dir}", ".")
    private["turn_runner"] = _with_private_env(private.get("turn_runner", run_turn), private_dir, state)
    return private


def _with_private_env(turn_runner: TurnRunner, private_dir: str, state: ReviewerPrivateState) -> TurnRunner:
    def run(cmd: list[str], *, env: Mapping[str, str] | None = None, **kwargs: Any) -> TurnResult:
        private_env = build_turn_env(env)
        private_env.update(_private_agent_state(private_env, private_dir, state))
        # why: concurrent `uv run` calls from different trees would keep re-pointing one shared environment.
        if _VENV_VARIABLE in private_env:
            private_env[_VENV_VARIABLE] = os.path.join(private_dir, "venv")
        return turn_runner(cmd, env=private_env, **kwargs)

    return run


def _private_agent_state(env: Mapping[str, str], private_dir: str, state: ReviewerPrivateState) -> dict[str, str]:
    shared_dir = env.get(state.variable) or os.path.expanduser(state.default_dir)
    state_dir = os.path.join(private_dir, "state")
    os.makedirs(state_dir, mode=_OWNER_ONLY, exist_ok=True)
    for name in state.linked or _entries_except(shared_dir, state.unlinked):
        shared, link = os.path.join(shared_dir, name), os.path.join(state_dir, name)
        if os.path.exists(shared) and not os.path.lexists(link):
            os.makedirs(os.path.dirname(link), mode=_OWNER_ONLY, exist_ok=True)
            os.symlink(os.path.abspath(shared), link)
    private = {state.variable: state_dir}
    if state.login_variable is not None:
        private[state.login_variable] = env.get(state.login_variable, os.path.abspath(shared_dir))
    if state.temp_variable is not None:
        private[state.temp_variable] = os.path.join(private_dir, "tmp")
        os.makedirs(private[state.temp_variable], mode=_OWNER_ONLY, exist_ok=True)
    return private


def _entries_except(shared_dir: str, unlinked: frozenset[str], parent: str = "") -> Generator[str]:
    for entry in os.listdir(os.path.join(shared_dir, parent)):
        name = os.path.join(parent, entry)
        if any(path.startswith(name + os.sep) for path in unlinked):
            yield from _entries_except(shared_dir, unlinked, name)
        elif name not in unlinked:
            yield name


# why: the turn log lands in the copy, and flow timing reads it from the reviewed tree after the copy is gone.
def _keep_turn_log(tree: str, private_dir: str) -> None:
    turn_log = os.path.join(tree, DEFAULT_LOG_RELPATH)
    try:
        if os.path.isfile(turn_log):
            os.replace(turn_log, f"{private_dir}{_KEPT_LOG_SUFFIX}")
    except OSError as error:
        logger.warning("Could not keep a reviewer's turn log (%s).", type(error).__name__)


def isolate_earlier_reviewers(
    repo_dir: str,
    earlier: Sequence[ReviewerResult],
    remove_scratch: Callable[[str, str], None],
    *,
    consequence: str,
    level: int,
) -> str | None:
    prefix = _iso.EARLIER_REVIEWERS_ISOLATION_PREFIX
    for result in earlier:
        try:
            remove_scratch(repo_dir, os.path.dirname(result.report_path))
        except (OSError, ValueError) as error:
            logger.log(level, "Could not remove reviewer %d's scratch directory; %s.", result.index, consequence)
            return _iso.isolation_failure_reason(prefix, error)
        if os.path.lexists(os.path.join(repo_dir, result.report_path)):
            return _iso.isolation_failure_reason(prefix, "an earlier report is still present")
    return None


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
