from __future__ import annotations

import contextlib
import dataclasses
import enum
import os
import subprocess
from collections.abc import Callable, Generator

from sandbox_executor.configuration_read_retry import CONFIGURATION_READ_ERROR
from sandbox_executor.git import run_git
from sandbox_executor.redaction import redact_agent_secrets

GitRunner = Callable[..., subprocess.CompletedProcess[str]]

_SHORT_SHA_LENGTH = 12


class ReattachStatus(enum.Enum):
    ON_BRANCH = "on_branch"
    REATTACHED = "reattached"
    REFUSED = "refused"


@dataclasses.dataclass(frozen=True)
class ReattachOutcome:
    status: ReattachStatus
    message: str
    held_by: str = ""


@dataclasses.dataclass(frozen=True)
class HeadState:
    target: str
    branch: str | None
    sha: str
    branch_tip: str | None

    @property
    def on_branch(self) -> bool:
        return self.branch == self.target

    @property
    def detached_at_tip(self) -> bool:
        return self.branch is None and bool(self.sha) and self.sha == self.branch_tip

    @property
    def detached_elsewhere(self) -> bool:
        return self.branch is None and bool(self.sha) and self.sha != self.branch_tip


@dataclasses.dataclass
class HeadGuardReport:
    outcome: ReattachOutcome | None = None

    @property
    def refused(self) -> bool:
        return self.outcome is not None and self.outcome.status is ReattachStatus.REFUSED


def _stdout(res: subprocess.CompletedProcess[str]) -> str:
    return res.stdout.strip() if res.returncode == 0 and isinstance(res.stdout, str) else ""


def read_head_state(repo_dir: str, branch: str, run: GitRunner | None = None) -> HeadState:
    git = run or run_git
    current = _stdout(git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, check=False)) or None
    sha = _stdout(git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=repo_dir, check=False))
    tip = _stdout(
        git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"], cwd=repo_dir, check=False)
    )
    return HeadState(target=branch, branch=current, sha=sha, branch_tip=tip or None)


def _refusal(state: HeadState) -> str | None:
    branch = state.target
    if not state.sha:
        return f"the worktree HEAD is not a readable commit; cannot re-attach '{branch}'"
    if state.branch:
        return f"the worktree is on branch '{state.branch}', not '{branch}'; refusing to switch branches"
    if not state.branch_tip:
        return (
            f"the worktree HEAD is detached at {state.sha[:_SHORT_SHA_LENGTH]} and the local branch '{branch}' "
            "does not exist; refusing to re-attach"
        )
    if state.detached_elsewhere:
        return (
            f"the worktree HEAD is detached at {state.sha[:_SHORT_SHA_LENGTH]}, not at the tip "
            f"{state.branch_tip[:_SHORT_SHA_LENGTH]} of '{branch}'; refusing to re-attach, because that would "
            f"change the checked-out tree. Check out '{branch}' by hand (uncommitted changes are kept by a plain "
            f"'git checkout {branch}') and resume."
        )
    return None


def _read_admin_file(admin_dir: str, name: str) -> str:
    try:
        with open(os.path.join(admin_dir, name), encoding="utf-8") as handle:
            return handle.read().strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _linked_worktree_path(admin_dir: str) -> str:
    gitdir = _read_admin_file(admin_dir, "gitdir")
    return os.path.dirname(os.path.normpath(os.path.join(admin_dir, gitdir))) if gitdir else admin_dir


def _branch_holders(common_dir: str, git: GitRunner) -> list[tuple[str, str]]:
    bare = _stdout(git(["config", "--file", os.path.join(common_dir, "config"), "--bool", "core.bare"], check=False))
    holders = [] if bare == "true" else [(common_dir, os.path.dirname(common_dir))]
    linked_root = os.path.join(common_dir, "worktrees")
    with contextlib.suppress(OSError):
        for name in sorted(os.listdir(linked_root)):
            admin_dir = os.path.join(linked_root, name)
            holders.append((admin_dir, _linked_worktree_path(admin_dir)))
    return holders


# why: git symbolic-ref skips the one-worktree-per-branch rule that checkout enforces, and the holder's directory may
# why: not be visible inside a container, so the repository's own admin files under the common dir are read instead
def worktree_holding_branch(repo_dir: str, branch: str, run: GitRunner | None = None) -> str | None:
    git = run or run_git
    common = _stdout(git(["rev-parse", "--git-common-dir"], cwd=repo_dir, check=False))
    own = _stdout(git(["rev-parse", "--absolute-git-dir"], cwd=repo_dir, check=False))
    if not common or not own:
        return None
    common_dir = os.path.realpath(os.path.join(repo_dir, common))
    wanted = f"ref: refs/heads/{branch}"
    for admin_dir, path in _branch_holders(common_dir, git):
        if os.path.realpath(admin_dir) != os.path.realpath(own) and _read_admin_file(admin_dir, "HEAD") == wanted:
            return path
    return None


def _held_elsewhere(repo_dir: str, state: HeadState, git: GitRunner) -> ReattachOutcome | None:
    holder = worktree_holding_branch(repo_dir, state.target, git)
    if holder is None:
        return None
    message = (
        f"the branch '{state.target}' is checked out in another worktree ({holder}); a branch is checked out in one "
        f"worktree only, so this worktree stays detached at {state.sha[:_SHORT_SHA_LENGTH]}"
    )
    return ReattachOutcome(ReattachStatus.REFUSED, message, held_by=holder)


def stale_resolver_worktree(repo_dir: str, branch: str, run: GitRunner | None = None) -> str | None:
    git = run or run_git
    state = read_head_state(repo_dir, branch, git)
    if not state.detached_elsewhere or not state.branch_tip or not worktree_holding_branch(repo_dir, branch, git):
        return None
    own = _stdout(git(["rev-parse", "--absolute-git-dir"], cwd=repo_dir, check=False))
    return (
        f"the mounted resolver worktree '{_linked_worktree_path(own)}' is detached at "
        f"{state.sha[:_SHORT_SHA_LENGTH]}, not at the tip {state.branch_tip[:_SHORT_SHA_LENGTH]} of '{branch}'; "
        "refusing to start on an older tree. Only this resolver worktree is out of date: it has to be made again at "
        "the tip, and no other worktree needs a repair."
    )


def reattach_branch(repo_dir: str, branch: str, run: GitRunner | None = None) -> ReattachOutcome:
    git = run or run_git
    state = read_head_state(repo_dir, branch, git)
    if state.on_branch:
        return ReattachOutcome(ReattachStatus.ON_BRANCH, f"the worktree is on '{branch}'")
    refusal = _refusal(state)
    if refusal:
        return ReattachOutcome(ReattachStatus.REFUSED, refusal)
    held_elsewhere = _held_elsewhere(repo_dir, state, git)
    if held_elsewhere is not None:
        return held_elsewhere
    ref = f"refs/heads/{branch}"
    res = git(["symbolic-ref", "-m", f"holon: re-attach {branch} at its tip", "HEAD", ref], cwd=repo_dir, check=False)
    if res.returncode != 0:
        detail = (res.stderr.strip() if isinstance(res.stderr, str) else "") or f"exit code {res.returncode}"
        return ReattachOutcome(
            ReattachStatus.REFUSED, f"could not re-attach '{branch}': {redact_agent_secrets(detail)}"
        )
    return ReattachOutcome(
        ReattachStatus.REATTACHED,
        f"re-attached '{branch}' (HEAD was detached at its tip {state.sha[:_SHORT_SHA_LENGTH]}; "
        "uncommitted changes kept)",
    )


def _repair(
    repo_dir: str, branch: str, step_label: str, log: Callable[[str], None], git: GitRunner
) -> ReattachOutcome | None:
    head = git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, check=False)
    if _stdout(head) == branch:
        return None
    if head.returncode != 0 and isinstance(head.stderr, str) and CONFIGURATION_READ_ERROR in head.stderr:
        # why: git already tried again for this read, and each further read of HEAD would only wait as long
        log(f"Warning: could not check the worktree HEAD after {step_label}: {redact_agent_secrets(head.stderr)}")
        return None
    state = read_head_state(repo_dir, branch, git)
    if not state.sha:
        return None
    where = f"on branch '{state.branch}'" if state.branch else f"detached at {state.sha[:_SHORT_SHA_LENGTH]}"
    log(f"Warning: {step_label} left the worktree HEAD {where} instead of on '{branch}'.")
    outcome = reattach_branch(repo_dir, branch, git)
    log(f"{step_label}: {outcome.message}.")
    return outcome


@contextlib.contextmanager
def head_guard(
    repo_dir: str, branch: str, step_label: str, log: Callable[[str], None], run: GitRunner | None = None
) -> Generator[HeadGuardReport]:
    git = run or run_git
    report = HeadGuardReport()
    armed = (_stdout(git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=repo_dir, check=False)) or None) == branch
    try:
        yield report
    finally:
        if armed:
            try:
                report.outcome = _repair(repo_dir, branch, step_label, log, git)
            except Exception as exc:
                # why: head_guard is diagnostic/repair only and must never mask the wrapped block's outcome
                log(f"Warning: could not check the worktree HEAD after {step_label}: {exc}")


def restore_branch(
    repo_dir: str, branch: str, step_label: str, log: Callable[[str], None], run: GitRunner | None = None
) -> None:
    git = run or run_git
    try:
        outcome = _repair(repo_dir, branch, step_label, log, git)
        if outcome is None or outcome.status is not ReattachStatus.REFUSED or outcome.held_by:
            return
        if not read_head_state(repo_dir, branch, git).branch_tip:
            return
        res = git(["checkout", branch], cwd=repo_dir, check=False)
        if res.returncode == 0:
            log(f"{step_label}: checked out '{branch}' (uncommitted changes carried over).")
            return
        detail = res.stderr.strip() if isinstance(res.stderr, str) else ""
        log(f"Warning: could not check out '{branch}' after {step_label}: {redact_agent_secrets(detail)}")
    except Exception as exc:
        # why: branch restoration is best-effort and must not hide the step's own result or exception
        log(f"Warning: could not restore '{branch}' after {step_label}: {exc}")
