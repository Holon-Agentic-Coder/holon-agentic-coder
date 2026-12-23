from __future__ import annotations

import copy
import logging
import os
import shutil
import tempfile
import threading
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

from sandbox_executor.agent_id import normalise_agent_id
from sandbox_executor.agent_runner import get_runner
from sandbox_executor.flow_observability import DEFAULT_LOG_RELPATH
from sandbox_executor.git import run_git
from sandbox_executor.review_request import ReviewRequest
from sandbox_executor.runners.antigravity import ANTIGRAVITY_WRITABLE_TMPFS
from sandbox_executor.runners.pi import CONTAINER_HOME
from sandbox_executor.turn_supervision import build_turn_env
from sandbox_executor.turns import TurnResult, TurnRunner, run_turn

__all__ = ["has_private_agent_state", "isolated_reviewer", "shared_credentials", "unlistable_reviewer_root"]

logger = logging.getLogger(__name__)

_ENTER_WITHOUT_LISTING = 0o300
_OWNER_ONLY = 0o700
_COPY_TIMEOUT_SECONDS = 300
_CLONE_REMOTE = "reviewed"
# why: another uid may own the workspace, and git hides the caller's `-c` settings from the upload-pack it starts. The
# why: wildcard covers only the source, the one repository upload-pack opens; clone and fetch check different paths.
_TRUSTED_SOURCE = "--upload-pack=git -c 'safe.directory=*' upload-pack"
_VENV_VARIABLE = "UV_PROJECT_ENVIRONMENT"
_KEPT_LOG_SUFFIX = ".turns.jsonl"


@dataclass(frozen=True)
class _AgentState:
    variable: str
    default_dir: str
    linked: tuple[str, ...] = ()
    unlinked: frozenset[str] = frozenset()
    temp_variable: str | None = None
    login_variable: str | None = None


# why: an agent CLI keeps transcripts in its state directory, so each reviewer gets its own and only the entries that
# why: hold credentials and settings are linked in.
_AGENT_STATES: Mapping[str, _AgentState] = {
    # why: claude saves a refreshed login by renaming a file over the old one, which would replace a link, so it is
    # why: pointed at the shared login instead.
    "claude": _AgentState(
        "CLAUDE_CONFIG_DIR",
        "~/.claude",
        ("settings.json",),
        temp_variable="CLAUDE_CODE_TMPDIR",
        login_variable="CLAUDE_SECURESTORAGE_CONFIG_DIR",
    ),
    # why: only HOME moves antigravity's state, and git, gh and uv read HOME too, so all of it is linked in except the
    # why: directories its read-only session mount leaves writable, the only ones that can hold a transcript.
    "antigravity": _AgentState(
        "HOME",
        "~",
        unlinked=frozenset(
            os.path.relpath(mount.partition(":")[0], CONTAINER_HOME) for mount in ANTIGRAVITY_WRITABLE_TMPFS
        ),
    ),
    "codex": _AgentState("CODEX_HOME", "~/.codex", ("auth.json", "config.toml")),
    "pi": _AgentState("PI_CODING_AGENT_DIR", "~/.pi/agent", ("auth.json", "models.json", "settings.json")),
    # why: uv keeps its interpreters in the same data directory that opencode reads from XDG_DATA_HOME.
    "opencode": _AgentState("XDG_DATA_HOME", "~/.local/share", (os.path.join("opencode", "auth.json"), "uv")),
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
def isolated_reviewer(
    request: ReviewRequest, seams: Mapping[str, Any], root: str, agent: str
) -> Generator[tuple[ReviewRequest, dict[str, Any]]]:
    state = _AGENT_STATES.get(normalise_agent_id(agent))
    if state is None:
        raise ValueError(f"runner '{agent}' cannot keep its transcripts private; use a reviewer concurrency of 1")
    private_dir = tempfile.mkdtemp(dir=root)
    tree = os.path.join(private_dir, "tree")
    try:
        _copy_reviewed_commit(request, tree)
        yield replace(request, repo_dir=tree), _private_seams(seams, private_dir, state)
    finally:
        _keep_turn_log(tree, private_dir)
        shutil.rmtree(private_dir, ignore_errors=True)


def _copy_reviewed_commit(request: ReviewRequest, tree: str) -> None:
    source = os.path.abspath(request.repo_dir)
    run_git(
        ["clone", "--quiet", "--shared", "--no-checkout", _TRUSTED_SOURCE, f"--origin={_CLONE_REMOTE}", source, tree],
        timeout=_COPY_TIMEOUT_SECONDS,
    )
    # why: git refuses to fetch into the branch that is checked out, so the copy is detached before the fetch.
    run_git(["checkout", "--quiet", "--detach", request.head_sha], cwd=tree, timeout=_COPY_TIMEOUT_SECONDS)
    # why: a clone files the source's local branches as remote ones, which could shadow the source's own `origin/*`.
    run_git(["remote", "remove", _CLONE_REMOTE], cwd=tree)
    refspecs = ["+refs/heads/*:refs/heads/*", "+refs/remotes/*:refs/remotes/*"]
    run_git(
        ["fetch", "--quiet", "--no-tags", _TRUSTED_SOURCE, source, *refspecs],
        cwd=tree,
        timeout=_COPY_TIMEOUT_SECONDS,
    )
    origin = run_git(["remote", "get-url", "origin"], cwd=source, check=False)
    if origin.returncode == 0:
        run_git(["remote", "add", "origin", origin.stdout.strip()], cwd=tree)


def _private_seams(seams: Mapping[str, Any], private_dir: str, state: _AgentState) -> dict[str, Any]:
    private = dict(seams)
    # why: the real path would differ per reviewer and break the shared prompt prefix, or name the shared tree.
    private["template_text"] = private["template_text"].replace("{repo_dir}", ".")
    private["turn_runner"] = _with_private_env(private.get("turn_runner", run_turn), private_dir, state)
    return private


def _with_private_env(turn_runner: TurnRunner, private_dir: str, state: _AgentState) -> TurnRunner:
    def run(cmd: list[str], *, env: Mapping[str, str] | None = None, **kwargs: Any) -> TurnResult:
        private_env = build_turn_env(env)
        private_env.update(_private_agent_state(private_env, private_dir, state))
        # why: concurrent `uv run` calls from different trees would keep re-pointing one shared environment.
        if _VENV_VARIABLE in private_env:
            private_env[_VENV_VARIABLE] = os.path.join(private_dir, "venv")
        return turn_runner(cmd, env=private_env, **kwargs)

    return run


def _private_agent_state(env: Mapping[str, str], private_dir: str, state: _AgentState) -> dict[str, str]:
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
