from __future__ import annotations

import logging
import re
import subprocess
import time
from collections.abc import Callable
from typing import Any

from sandbox_executor.git import run_git
from sandbox_executor.merge_commit_guard import push_refusal
from sandbox_executor.plan_ledger_agent_edit import (
    PUBLISHED_TIPS_ARGS,
    published_tips_of,
    unpublished_plan_ledger_refusal,
)
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import is_over_limit_rejection, named_push_rejection

logger = logging.getLogger(__name__)

DEFAULT_REMOTE = "origin"
_EXECUTION_MARKER = "E"
PUSH_ATTEMPTS = 3
PUSH_BACKOFF_SECONDS = 1.0
_STALE_TIP_MARKERS = ("non-fast-forward", "fetch first")
_TRANSIENT_NETWORK_BACKOFF_SECONDS: tuple[float, ...] = (5.0, 10.0, 20.0, 40.0, 45.0)
_TRANSIENT_NETWORK_ATTEMPTS = len(_TRANSIENT_NETWORK_BACKOFF_SECONDS) + 1
_TRANSIENT_NETWORK_MARKERS = (
    "could not resolve host",
    "temporary failure in name resolution",
    "connection reset",
    "connection refused",
    "connection timed out",
    "operation timed out",
    "network is unreachable",
    "the requested url returned error: 5",
)

_OBJECT_ID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@+-]*\Z")
_REMOTE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")


class HostRemoteError(RuntimeError):
    def __init__(self, operation: str, branch: str, remote: str, detail: str) -> None:
        self.operation = operation
        self.branch = branch
        self.remote = remote
        self.detail = redact_agent_secrets(detail)
        super().__init__(f"host {operation} of '{branch}' through remote '{remote}' failed: {self.detail}")


def fetch_base(repo_dir: str, branch: str, remote: str = DEFAULT_REMOTE) -> None:
    unsafe = _name_error("fetch", branch, remote)
    if unsafe:
        raise HostRemoteError("fetch", branch, remote, unsafe)
    refspec = f"+refs/heads/{branch}:refs/remotes/{remote}/{branch}"
    res = run_git(["fetch", "--no-tags", "--", remote, refspec], cwd=repo_dir, check=False, timeout=300)
    if res.returncode != 0:
        detail = (res.stderr or "").strip() if isinstance(res.stderr, str) else ""
        raise HostRemoteError("fetch", branch, remote, detail or f"git fetch exited with code {res.returncode}")


def _is_branch_name(name: str) -> bool:
    return (
        bool(_BRANCH_NAME.match(name))
        and not any(bad in name for bad in ("..", "//", "/.", ".lock/"))
        and not name.endswith(("/", ".", ".lock"))
    )


def _name_error(verb: str, branch: str, remote: str) -> str | None:
    if not _is_branch_name(branch):
        return f"refusing to {verb}: the target branch name is not a plain branch name"
    if not _REMOTE_NAME.match(remote) or remote.endswith((".", ".lock")):
        return f"refusing to {verb}: the remote name is not a plain remote name"
    return None


def _push_input_error(source: str, branch: str, remote: str) -> str | None:
    # why: a role container supplies the source, so option-looking values and '+' must be refused
    if not (_OBJECT_ID.match(source) or (source.startswith("refs/heads/") and _is_branch_name(source[11:]))):
        return "refusing to push: the source is not a full hex object id or a refs/heads/ ref"
    return _name_error("push", branch, remote)


def _push_subject(source: str, branch: str, remote: str) -> str:
    shown = source[:12] if _OBJECT_ID.match(source) else source
    return f"host push of {shown} to '{branch}' through '{remote}'"


def _refuse_unproven_merge(repo_dir: str, source: str, branch: str, remote: str, commit_follows: bool = False) -> None:
    # why: only a plain branch name becomes part of a ref name, and no merge record exists under any other name
    refusal = push_refusal(repo_dir, branch, source, commit_follows) if _is_branch_name(branch) else None
    if refusal:
        raise HostRemoteError("push", branch, remote, f"refusing to push: {refusal}")


def _push_commit_once(repo_dir: str, source: str, branch: str, remote: str = DEFAULT_REMOTE) -> None:
    unsafe = _push_input_error(source, branch, remote)
    if unsafe:
        raise HostRemoteError("push", branch, remote, unsafe)
    _refuse_unproven_merge(repo_dir, source, branch, remote)
    res = run_git(["push", "--", remote, f"{source}:refs/heads/{branch}"], cwd=repo_dir, check=False, timeout=300)
    if res.returncode != 0:
        detail = (res.stderr or "").strip() if isinstance(res.stderr, str) else ""
        detail = detail or f"git push exited with code {res.returncode}"
        raise HostRemoteError("push", branch, remote, named_push_rejection(branch, detail))


def _is_permanent_refusal(detail: str) -> bool:
    # why: retrying an input refusal, an over-long ref, a stale tip or a missing workflow scope cannot succeed
    lowered = detail.lower()
    return (
        lowered.startswith("refusing to push:")
        or is_over_limit_rejection(lowered)
        or any(marker in lowered for marker in _STALE_TIP_MARKERS)
        or ("workflow" in lowered and "scope" in lowered)
    )


def _is_transient_network_failure(detail: str) -> bool:
    lowered = detail.lower()
    return any(marker in lowered for marker in _TRANSIENT_NETWORK_MARKERS)


def _backoff_seconds(attempt: int) -> float:
    return PUSH_BACKOFF_SECONDS * 2 ** (attempt - 1)


def _push_failure_plan(detail: str, attempt: int) -> tuple[bool, int, float | None]:
    if _is_permanent_refusal(detail):
        return False, PUSH_ATTEMPTS, None
    if _is_transient_network_failure(detail):
        wait = _TRANSIENT_NETWORK_BACKOFF_SECONDS[attempt - 1] if attempt < _TRANSIENT_NETWORK_ATTEMPTS else None
        return True, _TRANSIENT_NETWORK_ATTEMPTS, wait
    wait = _backoff_seconds(attempt) if attempt < PUSH_ATTEMPTS else None
    return False, PUSH_ATTEMPTS, wait


def _format_push_failure(
    exc: HostRemoteError,
    attempt: int,
    attempt_limit: int,
    wait_seconds: float | None,
    is_transient: bool,
) -> str:
    if is_transient:
        next_wait = f"{wait_seconds:g}s" if wait_seconds is not None else "0s"
        return (
            f"host push of '{exc.branch}' through '{exc.remote}' failed due to transient infrastructure "
            f"on attempt {attempt} of {attempt_limit} (next wait {next_wait}): {exc.detail}"
        )
    return (
        f"host push of '{exc.branch}' through '{exc.remote}' failed on attempt {attempt} of {attempt_limit}: "
        f"{exc.detail}"
    )


def push_commit(
    repo_dir: str,
    source: str,
    branch: str,
    remote: str = DEFAULT_REMOTE,
    log: Callable[[str], None] | None = None,
) -> None:
    subject = _push_subject(source, branch, remote)
    started = time.monotonic()
    for attempt in range(1, max(PUSH_ATTEMPTS, _TRANSIENT_NETWORK_ATTEMPTS) + 1):
        try:
            _push_commit_once(repo_dir, source, branch, remote)
            logger.info("%s done in %.1f s (%d attempt(s))", subject, time.monotonic() - started, attempt)
            return
        except HostRemoteError as exc:
            is_transient, attempt_limit, wait_seconds = _push_failure_plan(exc.detail, attempt)
            if log is not None:
                log(_format_push_failure(exc, attempt, attempt_limit, wait_seconds, is_transient))
            if wait_seconds is None:
                logger.info("%s failed in %.1f s (%d attempt(s))", subject, time.monotonic() - started, attempt)
                raise
            time.sleep(wait_seconds)


def _retry_transient_push(run: Callable[..., Any], args: list[str], cwd: str, log: Callable[[str], None]) -> Any:
    attempt = 1
    while True:
        result = run(args, cwd=cwd, check=False)
        detail = result.stderr.strip() if isinstance(result.stderr, str) else ""
        is_last_attempt = attempt == _TRANSIENT_NETWORK_ATTEMPTS
        if result.returncode == 0 or is_last_attempt or not _is_transient_network_failure(detail):
            return result
        wait_seconds = _TRANSIENT_NETWORK_BACKOFF_SECONDS[attempt - 1]
        log(
            f"host git {' '.join(args)} failed due to transient infrastructure on attempt {attempt} of "
            f"{_TRANSIENT_NETWORK_ATTEMPTS} (next wait {wait_seconds:g}s): {redact_agent_secrets(detail)}"
        )
        time.sleep(wait_seconds)
        attempt += 1


def remote_error(operation: Callable[..., Any], *args: Any) -> str | None:
    try:
        operation(*args)
    except HostRemoteError as exc:
        return str(exc)
    return None


def new_local_child_branches(repo_dir: str, parent_prefix: str, marker: str, before: set[str]) -> list[str]:
    pattern = re.compile(rf"^{re.escape(parent_prefix)}/{re.escape(marker)}-\d+-[^/]+/_$")
    res = run_git(
        ["for-each-ref", "--format=%(refname:short)", f"refs/heads/{parent_prefix}/"], cwd=repo_dir, check=False
    )
    stdout = res.stdout if isinstance(res.stdout, str) else ""
    return sorted(name for line in stdout.splitlines() if pattern.match(name := line.strip()) and name not in before)


def publish_new_child_branches(
    repo_dir: str, parent_prefix: str, marker: str, before: set[str], log: Callable[[str], None] | None = None
) -> list[str]:
    pushed = new_local_child_branches(repo_dir, parent_prefix, marker, before)
    if marker == _EXECUTION_MARKER:
        for branch in pushed:
            _refuse_agent_plan_ledger_edit(repo_dir, f"refs/heads/{branch}", branch)
    for branch in pushed:
        push_commit(repo_dir, f"refs/heads/{branch}", branch, DEFAULT_REMOTE, log)
    return pushed


def _run_git_timeout_as_failure(args: list[str], cwd: str, check: bool = False) -> Any:
    try:
        return run_git(args, cwd=cwd, check=check)
    except TimeoutError as exc:
        return subprocess.CompletedProcess(["git", *args], 124, "", f"operation timed out: {exc}")


def _retried_published_tips(repo_dir: str) -> list[str] | None:
    res = _retry_transient_push(_run_git_timeout_as_failure, PUBLISHED_TIPS_ARGS, repo_dir, logger.warning)
    return published_tips_of(res)


def _origin_published_tips(repo_dir: str, branch: str, log: Callable[[str], None]) -> list[str]:
    res = _retry_transient_push(_run_git_timeout_as_failure, PUBLISHED_TIPS_ARGS, repo_dir, log)
    tips = published_tips_of(res)
    if tips is not None:
        return tips
    detail = res.stderr.strip() if isinstance(res.stderr, str) else ""
    # why: a failed listing is a remote failure, not a ledger refusal, so it is not worded as 'refusing to push'
    raise HostRemoteError(
        "ls-remote", branch, DEFAULT_REMOTE, detail or f"git ls-remote exited with code {res.returncode}"
    )


def _origin_branch_tip(repo_dir: str, branch: str, log: Callable[[str], None] | None = None) -> str | None:
    args = ["ls-remote", "--heads", "--", DEFAULT_REMOTE, f"refs/heads/{branch}"]
    res = _retry_transient_push(_run_git_timeout_as_failure, args, repo_dir, log or logger.warning)
    if res.returncode != 0 or not isinstance(res.stdout, str):
        detail = res.stderr.strip() if isinstance(res.stderr, str) else ""
        raise HostRemoteError(
            "ls-remote", branch, DEFAULT_REMOTE, detail or f"git ls-remote exited with code {res.returncode}"
        )
    tips = [fields[0] for line in res.stdout.splitlines() if (fields := line.split())]
    return tips[0] if tips else None


def _refuse_agent_plan_ledger_edit(
    repo_dir: str, source: str, branch: str, log: Callable[[str], None] | None = None
) -> None:
    _refuse_unproven_merge(repo_dir, source, branch, DEFAULT_REMOTE, commit_follows=True)
    tips = _origin_published_tips(repo_dir, branch, log or logger.warning)
    refusal = unpublished_plan_ledger_refusal(repo_dir, source, tips)
    if refusal:
        raise HostRemoteError("push", branch, DEFAULT_REMOTE, f"refusing to push: {refusal}")
