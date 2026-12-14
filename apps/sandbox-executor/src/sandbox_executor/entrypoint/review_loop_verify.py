from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable

from sandbox_executor.entrypoint.executor.impacted_tests import (
    FULL_SUITE_COMMAND,
    resolve_impacted_tests,
)
from sandbox_executor.entrypoint.rejected_attempt import clear_rejected_attempts
from sandbox_executor.entrypoint.resolver_doc_only import (
    _documentation_only_change,
    _register_untracked,
    _repo_wide_scan_tests,
    _status_entries,
)
from sandbox_executor.entrypoint.resolver_test_failure import resolver_test_verdict
from sandbox_executor.entrypoint.review_failure_detail import clear_full_output, with_short_summary
from sandbox_executor.entrypoint.review_loop_commit import (
    _RESOLVER_PATHSPEC,
    RunCmd,
    _bounded_error_context,
)
from sandbox_executor.entrypoint.review_loop_prompt import targeted_impacted_command
from sandbox_executor.entrypoint.review_markdown_gate import MarkdownGateOutcome
from sandbox_executor.entrypoint.review_verification import verification_error
from sandbox_executor.entrypoint.uv_lock import LockfileMismatchError, frozen_env
from sandbox_executor.env_resolve import env_value, is_truthy

logger = logging.getLogger("holon.entrypoint.review_loop")


@dataclasses.dataclass(frozen=True)
class VerifyCallbacks:
    run_cmd: RunCmd
    check_lockfile: Callable[..., str | None]
    run_markdown_gate: Callable[..., MarkdownGateOutcome]


def _verify_before_push(
    repo_dir: str, iteration: int | None = None, *, callbacks: VerifyCallbacks
) -> tuple[bool, bool, str | None]:
    try:
        lock_problem = callbacks.check_lockfile(repo_dir)
    except LockfileMismatchError as exc:
        return False, False, f"Resolver pre-push verification failed: {_bounded_error_context(str(exc))}"
    if lock_problem:
        return False, False, f"Resolver pre-push verification could not run: {_bounded_error_context(lock_problem)}"
    lint_res = callbacks.run_cmd(["uv", "run", "task", "lint"], cwd=repo_dir, env=frozen_env(cwd=repo_dir), check=False)
    if lint_res.returncode != 0:
        return False, False, verification_error("lint", lint_res, _bounded_error_context)
    markdown = callbacks.run_markdown_gate(
        repo_dir, lambda args: callbacks.run_cmd(args, cwd=repo_dir, check=False), _RESOLVER_PATHSPEC
    )
    if markdown.error:
        return False, False, f"Resolver pre-push markdown formatting failed: {_bounded_error_context(markdown.error)}"
    if markdown.formatted:
        logger.info("Resolver formatted Markdown files: %s", ", ".join(markdown.formatted))
    return _verify_tests(repo_dir, iteration, callbacks=callbacks)


def _remote_covers_pushed_head(remote_ci_enabled: bool | None) -> bool:
    if remote_ci_enabled is not None:
        return remote_ci_enabled
    return not is_truthy(env_value("HOLON_DISABLE_REMOTE_CI"))


_PORCELAIN_STATUS_WIDTH = 3
_RENAME_STATUS_CODES = frozenset({"R", "C"})


def _worktree_paths(entries: list[str]) -> list[str]:
    paths: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        if len(entry) > _PORCELAIN_STATUS_WIDTH:
            paths.append(entry[_PORCELAIN_STATUS_WIDTH:])
            # why: a rename or copy entry keeps its original path in the next -z field, which is not a separate change
            if entry[0] in _RENAME_STATUS_CODES or entry[1] in _RENAME_STATUS_CODES:
                index += 1
        index += 1
    return paths


def _changed_worktree_paths(repo_dir: str, run_cmd: RunCmd) -> tuple[str, ...]:
    entries = _status_entries(repo_dir, run_cmd, _RESOLVER_PATHSPEC)
    if entries is None:
        return ()
    return tuple(dict.fromkeys(_worktree_paths(entries)))


def _pre_push_test_command(repo_dir: str, run_cmd: RunCmd, remote_ci_enabled: bool | None) -> tuple[str, ...]:
    if not _remote_covers_pushed_head(remote_ci_enabled):
        return FULL_SUITE_COMMAND
    selection = resolve_impacted_tests(repo_dir, _changed_worktree_paths(repo_dir, run_cmd))
    return FULL_SUITE_COMMAND if selection.runs_full_suite else targeted_impacted_command(selection.files)


def _verify_tests(
    repo_dir: str,
    iteration: int | None,
    *,
    callbacks: VerifyCallbacks,
    remote_ci_enabled: bool | None = None,
) -> tuple[bool, bool, str | None]:
    run_cmd = callbacks.run_cmd
    documentation = _documentation_only_change(repo_dir, run_cmd, _RESOLVER_PATHSPEC)
    test_env = with_short_summary(frozen_env(cwd=repo_dir))
    if documentation:
        logger.info(
            "Resolver pre-push: only documentation changed (%d); the full test suite is left to CI.", len(documentation)
        )
        scans = _repo_wide_scan_tests(repo_dir)
        if not scans:
            return True, True, None
        register_error = _register_untracked(repo_dir, run_cmd, _RESOLVER_PATHSPEC)
        if register_error:
            detail = _bounded_error_context(register_error)
            return True, False, f"Resolver pre-push could not register new files: {detail}"
        scan_res = run_cmd(["uv", "run", "pytest", "-q", *scans], cwd=repo_dir, env=test_env, check=False)
        if scan_res.returncode != 0:
            return True, False, verification_error("test", scan_res, _bounded_error_context)
        return True, True, None
    test_command = _pre_push_test_command(repo_dir, run_cmd, remote_ci_enabled)
    test_res = run_cmd(list(test_command), cwd=repo_dir, env=test_env, check=False)
    verdict = resolver_test_verdict(repo_dir, test_res) if test_res.returncode != 0 else None
    if verdict is not None and not verdict.cleared:
        error = verification_error("test", test_res, _bounded_error_context, workspace=repo_dir, iteration=iteration)
        return True, False, f"{error}\n{verdict.note}" if verdict.note else error
    if verdict is not None:
        logger.info("Resolver pre-push test failure cleared: %s", verdict.note)
    clear_full_output(repo_dir, "test")
    clear_rejected_attempts(repo_dir)
    return True, True, None
