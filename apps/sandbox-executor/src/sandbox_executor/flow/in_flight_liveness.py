from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sandbox_executor.flow.in_flight import (
    PULL_REQUEST_OPEN,
    AdmissionUnavailable,
    GitRunner,
    InFlightFlow,
    command_failure,
    host_git,
    pull_request_of_branch,
)
from sandbox_executor.redaction import redact_agent_secrets

if TYPE_CHECKING:
    from sandbox_executor.flow.github.merge import GhRunner

FOUND_ON_REMOTE = "remote"
FOUND_LOCALLY = "local"
PS_TIMEOUT_SECONDS = 5.0
_REMOTE_PREFIX = "refs/remotes/origin/"
_FETCH_COMMAND = "git fetch --prune origin"
_PATH_NAME_CHARS = r"\w.+@~\-"

ProcessCommands = Callable[[], list[str] | None]


def fetch_origin(repo_dir: str, run_git: GitRunner | None = None) -> AdmissionUnavailable | None:
    try:
        result = (run_git or host_git)(["fetch", "--prune", "origin"], repo_dir)
    except (TimeoutError, OSError) as exc:
        return AdmissionUnavailable(f"'{_FETCH_COMMAND}' failed: {redact_agent_secrets(str(exc))[:300]}")
    return command_failure(_FETCH_COMMAND, result) if result.returncode != 0 else None


def remote_branches(repo_dir: str, run_git: GitRunner | None = None) -> frozenset[str] | AdmissionUnavailable:
    result = (run_git or host_git)(["for-each-ref", "--format=%(refname)", "refs/remotes/origin"], repo_dir)
    if result.returncode != 0:
        return command_failure("git for-each-ref refs/remotes/origin", result)
    lines = (result.stdout or "").splitlines()
    return frozenset(line.removeprefix(_REMOTE_PREFIX) for line in lines if line.startswith(_REMOTE_PREFIX))


def _proc_command(proc_root: str, pid: str) -> str:
    try:
        with open(os.path.join(proc_root, pid, "cmdline"), "rb") as handle:
            raw = handle.read()
    except OSError:
        return ""
    return " ".join(part for part in raw.decode("utf-8", errors="replace").split("\0") if part)


def _ps_commands() -> list[str] | None:
    try:
        result = subprocess.run(
            ["ps", "-A", "-o", "args="], capture_output=True, text=True, timeout=PS_TIMEOUT_SECONDS, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return [line.strip() for line in result.stdout.splitlines() if line.strip()] if result.returncode == 0 else None


def host_process_commands(proc_root: str = "/proc") -> list[str] | None:
    if not os.path.isdir(proc_root):
        return _ps_commands()
    try:
        pids = [entry for entry in os.listdir(proc_root) if entry.isdigit()]
    except OSError:
        return None
    return [command for pid in pids if (command := _proc_command(proc_root, pid))]


def names_worktree(command: str, worktree: str) -> bool:
    paths = {os.path.abspath(worktree).rstrip("/"), os.path.realpath(worktree).rstrip("/")}
    return any(
        re.search(rf"(?<![{_PATH_NAME_CHARS}/]){re.escape(path)}(?![{_PATH_NAME_CHARS}])", command)
        for path in paths
        if path
    )


@dataclass(frozen=True)
class BlockerProvenance:
    ref: str
    found: str
    pull_request_number: int | None = None
    pull_request_state: str | None = None

    def describe(self) -> str:
        where = "on the remote (origin)" if self.found == FOUND_ON_REMOTE else "locally"
        if self.pull_request_number is None:
            return f"ref {self.ref} found {where}; no pull request"
        return f"ref {self.ref} found {where}; pull request #{self.pull_request_number} {self.pull_request_state}"


@dataclass(frozen=True)
class RunnerEvidence:
    remote: frozenset[str]
    execution_branches: Mapping[str, str]
    lock_holders: frozenset[str]
    process_commands: ProcessCommands


def _holds_run_lock(flow: InFlightFlow, evidence: RunnerEvidence) -> bool:
    return flow.worktree is not None and os.path.realpath(flow.worktree) in evidence.lock_holders


def _needs_process_listing(flow: InFlightFlow, evidence: RunnerEvidence) -> bool:
    return (
        flow.number is None
        and (evidence.execution_branches.get(flow.plan_branch) or flow.plan_branch) in evidence.remote
        and not _holds_run_lock(flow, evidence)
    )


def _process_commands_if_needed(
    candidates: list[InFlightFlow], evidence: RunnerEvidence
) -> tuple[str, ...] | AdmissionUnavailable:
    if not any(_needs_process_listing(flow, evidence) for flow in candidates):
        return ()
    commands = evidence.process_commands()
    if commands is None:
        return AdmissionUnavailable("the running processes could not be listed")
    return tuple(commands)


def _runner_is_live(flow: InFlightFlow, evidence: RunnerEvidence, commands: tuple[str, ...]) -> bool:
    if _holds_run_lock(flow, evidence):
        return True
    return flow.worktree is not None and any(names_worktree(command, flow.worktree) for command in commands)


def _pull_request_provenance(flow: InFlightFlow, evidence: RunnerEvidence) -> BlockerProvenance | None:
    head = flow.head or ""
    return BlockerProvenance(head, FOUND_ON_REMOTE, flow.number, PULL_REQUEST_OPEN) if head in evidence.remote else None


def _local_provenance(
    repo_dir: str, flow: InFlightFlow, evidence: RunnerEvidence, commands: tuple[str, ...], run_gh: GhRunner | None
) -> BlockerProvenance | AdmissionUnavailable | None:
    # why: a flow whose executor still runs has recorded no execution branch yet, so its plan branch stands in
    ref = evidence.execution_branches.get(flow.plan_branch) or flow.plan_branch
    if ref not in evidence.remote or not _runner_is_live(flow, evidence, commands):
        return None
    if flow.plan_branch not in evidence.execution_branches:
        return BlockerProvenance(ref, FOUND_ON_REMOTE)
    pull_request = pull_request_of_branch(repo_dir, ref, run_gh)
    if pull_request is None or isinstance(pull_request, AdmissionUnavailable):
        return pull_request or BlockerProvenance(ref, FOUND_ON_REMOTE)
    if pull_request.state != PULL_REQUEST_OPEN:
        return None
    return BlockerProvenance(ref, FOUND_ON_REMOTE, pull_request.number, pull_request.state)


def flows_in_flight(
    repo_dir: str, candidates: list[InFlightFlow], evidence: RunnerEvidence, run_gh: GhRunner | None = None
) -> list[tuple[InFlightFlow, BlockerProvenance]] | AdmissionUnavailable:
    commands = _process_commands_if_needed(candidates, evidence)
    if isinstance(commands, AdmissionUnavailable):
        return commands
    kept: list[tuple[InFlightFlow, BlockerProvenance]] = []
    for flow in candidates:
        provenance: BlockerProvenance | AdmissionUnavailable | None
        if flow.number is not None:
            provenance = _pull_request_provenance(flow, evidence)
        else:
            provenance = _local_provenance(repo_dir, flow, evidence, commands, run_gh)
        if isinstance(provenance, AdmissionUnavailable):
            return provenance
        if provenance is not None:
            kept.append((flow, provenance))
    return kept
