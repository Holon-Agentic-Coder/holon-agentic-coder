from __future__ import annotations

import functools
import logging
import os
import subprocess
from collections.abc import Callable, Mapping
from typing import Any

from sandbox_executor.budgets import resolve_review_ci_wait_seconds
from sandbox_executor.flow.github.ci import resolve_ci_registration_timeout
from sandbox_executor.flow.github.ci_failure_detail import STEP_LOOKUP_TIMEOUT_SECONDS, parse_run_id
from sandbox_executor.flow.github.ci_final_head_seams import (
    Probe,
    _failed_checks_by_name,
    _FinalHeadCheck,
    _resolve_final_head,
)
from sandbox_executor.flow.github.ci_reverify import approved_head_of
from sandbox_executor.flow.github.ci_timing_rerun import _dispatch_rerun, _wait_for_rerun_start
from sandbox_executor.flow.github.ci_wait import CiWaitPolicy

logger = logging.getLogger(__name__)

BOOKKEEPING_PATH_PREFIXES = ("plans/", "executions/", "holon-knowledge/")


def _git_lines(repo_dir: str, env: Mapping[str, str], args: list[str]) -> list[str] | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=False,
            timeout=STEP_LOOKUP_TIMEOUT_SECONDS,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _approved_side_code(repo_dir: str, env: Mapping[str, str], approved: str, head: str) -> list[str] | None:
    approved_side = _git_lines(repo_dir, env, ["diff", "--name-only", f"{head}...{approved}", "--"])
    if approved_side is None:
        return None
    return [path for path in approved_side if not path.startswith(BOOKKEEPING_PATH_PREFIXES)]


def _net_range(approved: str, head: str, approved_side_code: list[str]) -> str:
    # why: three-dot hides approved-side changes; a rewrite that dropped approved code keeps the two-dot tree diff
    return f"{approved}..{head}" if approved_side_code else f"{approved}...{head}"


def _net_changed_paths(
    repo_dir: str, env: Mapping[str, str], approved: str, head: str, approved_side_code: list[str]
) -> list[str] | None:
    revision_range = _net_range(approved, head, approved_side_code)
    return _git_lines(repo_dir, env, ["diff", "--name-only", revision_range, "--"])


def _git_changed_paths(repo_dir: str, proxy_env: Mapping[str, str]) -> Callable[[str, str], list[str] | None]:
    env = {**os.environ, **proxy_env, "DOCKER_CLI_HINTS": "false"}

    def changed(approved: str, head: str) -> list[str] | None:
        dropped = _approved_side_code(repo_dir, env, approved, head)
        if dropped is None:
            logger.warning("Final-head diff %s...%s failed", head, approved)
            return None
        paths = _net_changed_paths(repo_dir, env, approved, head, dropped)
        if paths is None:
            logger.warning("Final-head diff %s failed", _net_range(approved, head, dropped))
        return paths

    return changed


def _own_and_resolved_paths(repo_dir: str, env: Mapping[str, str], revision_range: str) -> set[str] | None:
    first_parent_log = ["log", "--first-parent", "--name-only", "--format="]
    own = _git_lines(repo_dir, env, [*first_parent_log, "--no-merges", revision_range])
    # why: a clean merge of the target branch is invisible to the combined diff, a hand-resolved conflict is listed
    resolved = _git_lines(repo_dir, env, [*first_parent_log, "--merges", "--cc", revision_range])
    if own is None or resolved is None:
        return None
    return set(own) | set(resolved)


def _pr_own_changed_paths(repo_dir: str, proxy_env: Mapping[str, str]) -> Callable[[str, str], list[str] | None]:
    env = {**os.environ, **proxy_env, "DOCKER_CLI_HINTS": "false"}

    def changed(approved: str, head: str) -> list[str] | None:
        dropped = _approved_side_code(repo_dir, env, approved, head)
        if dropped is None:
            return None
        net = _net_changed_paths(repo_dir, env, approved, head, dropped)
        own_or_resolved = _own_and_resolved_paths(repo_dir, env, f"{approved}..{head}")
        if net is None or own_or_resolved is None:
            return None
        return sorted((set(net) & own_or_resolved) | set(dropped))

    return changed


def _bookkeeping_only(paths: list[str] | None) -> bool:
    if not paths:
        return False
    return all(path.startswith(BOOKKEEPING_PATH_PREFIXES) for path in paths)


def _failed_run_ids(ci_status: dict[str, Any], names: list[str]) -> list[str] | None:
    run_ids: list[str] = []
    for check in _failed_checks_by_name(ci_status, names):
        run_id = parse_run_id(check.get("link"))
        if run_id is None:
            return None
        if run_id not in run_ids:
            run_ids.append(run_id)
    return run_ids


def _eligible_run_ids(check: _FinalHeadCheck, record: dict[str, Any], ci_status: dict[str, Any]) -> list[str] | None:
    if ci_status.get("pending", 0) > 0:
        return None
    failed_details = record["failed_details"]
    if not failed_details or not all(detail.get("timing_gate") for detail in failed_details):
        return None
    approved = (check.seams.approved_head or (lambda: approved_head_of(check.context)))()
    if not approved:
        return None
    measured_head = _resolve_final_head(check)
    if not measured_head:
        return None
    paths = (check.seams.changed_paths or _pr_own_changed_paths(check.repo_dir, check.seams.proxy_env))(
        approved, measured_head
    )
    if paths is None or not all(path.startswith(BOOKKEEPING_PATH_PREFIXES) for path in paths):
        return None
    return _failed_run_ids(ci_status, record["failed_checks"])


def _rerun_timing_once(
    check: _FinalHeadCheck,
    record: dict[str, Any],
    run_ids: list[str],
    select_probe: Callable[[_FinalHeadCheck], tuple[Probe, str | None]],
    classify_settled: Callable[[_FinalHeadCheck], tuple[dict[str, Any], dict[str, Any]]],
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    seams = check.seams
    rerun = seams.rerun_dispatcher or functools.partial(_dispatch_rerun, check.github)
    if not all(rerun(run_id) for run_id in run_ids):
        return None
    probe = select_probe(check)[0]
    policy = seams.policy or CiWaitPolicy(resolve_review_ci_wait_seconds(os.environ))
    registration_timeout = resolve_ci_registration_timeout(seams.registration_timeout)
    _wait_for_rerun_start(probe, record["failed_checks"], policy, registration_timeout)
    return classify_settled(check)
