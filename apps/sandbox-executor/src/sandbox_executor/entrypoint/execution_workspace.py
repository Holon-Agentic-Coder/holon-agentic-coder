from __future__ import annotations

import os
import re
import subprocess
import time

from sandbox_executor.agent_runner import SANDBOX_WORKSPACE_MOUNT
from sandbox_executor.bounded_retry import BoundedRetry, FailedAttempt
from sandbox_executor.entrypoint.partial_resume import (
    ResumeStart,
    intent_branch_tip,
    plan_lineage_refusal,
    resume_from_branch_tip,
)
from sandbox_executor.failure_mode_leftovers import (
    FAILURE_MODES_DIR,
    is_failure_mode_leftover,
    is_untracked_failure_mode_leftover,
)
from sandbox_executor.git import GitRepository
from sandbox_executor.git_object_retry import is_unreadable_object_text
from sandbox_executor.ledger.fragments import PENDING_DIR_REL
from sandbox_executor.ref_names import from_branch_ref
from sandbox_executor.workspace_mount import workspace_mounted as workspace_mounted

_PARTIAL_BRANCH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/E-\d+-[A-Za-z0-9._-]+/_$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_WALK_IGNORED_DIRS = (".git", ".venv", "node_modules")
_CONFIGURATION_READ_ERROR = "unknown error occurred while reading the configuration files"


class _ConfigurationUnreadableError(RuntimeError):
    pass


def start_branch_from_host_fetch(repo: GitRepository, repo_dir: str, base_branch: str, new_branch: str) -> None:
    # why: tests mount a scratch repository by patching this module's SANDBOX_WORKSPACE_MOUNT
    if not workspace_mounted(SANDBOX_WORKSPACE_MOUNT):
        raise RuntimeError("the host worktree is not mounted at the sandbox workspace; this role never clones")
    base_tip = validate_mounted_workspace(repo, repo_dir, base_branch)
    repo.run(["checkout", "-B", new_branch, base_tip])


ENGINE_OWNED_LEDGER_PATHS = (
    "holon-knowledge/ledger/intents.jsonl",
    "holon-knowledge/ledger/plans.jsonl",
    "holon-knowledge/ledger/executions.jsonl",
)
ENGINE_OWNED_LEDGER_DIRS = (PENDING_DIR_REL,)
ENGINE_OWNED_NOTES_GLOB = "executions/E-*.md"
ENGINE_OWNED_PLAN_DIR_PREFIX = "plans/I-"
# why: ledgers and execution notes are engine-owned; interrupted runs leave them dirty and salvage never commits them
_ENGINE_OWNED_EXCLUDES = (
    *(f":(exclude){path}" for path in (*ENGINE_OWNED_LEDGER_PATHS, *ENGINE_OWNED_LEDGER_DIRS)),
    f":(exclude){ENGINE_OWNED_NOTES_GLOB}",
)

# why: proxy sidecar scratch artifacts (wire logs, cache dirs, SQLite databases) never belong in Stage 3 commits
_SCRATCH_DIR_NAMES = frozenset({"mitm_wire_logs", "wire_logs", "wire-logs", "cache", "proxy-cache", "to" + "do"})
_SCRATCH_FILE_RE = re.compile(
    r"(?:^|/)(?:wire_log[^/]*\.(?:json|jsonl|log)|[^/]*\.(?:db|sqlite|sqlite3)(?:-(?:shm|wal|journal))?)$",
    re.IGNORECASE,
)


def is_sidecar_scratch_path(path: str) -> bool:
    clean = path.strip().removeprefix("./").strip("/")
    if not clean:
        return False
    parts = clean.split("/")
    if any(part in _SCRATCH_DIR_NAMES for part in parts):
        return True
    return bool(_SCRATCH_FILE_RE.search(clean))


def split_sidecar_scratch_paths(paths: list[str]) -> tuple[list[str], list[str]]:
    kept: list[str] = []
    skipped: list[str] = []
    for path in paths:
        (skipped if is_sidecar_scratch_path(path) else kept).append(path)
    return kept, skipped


def format_skipped_scratch_message(skipped: list[str]) -> str:
    joined = ", ".join(dict.fromkeys(skipped))
    return f"Skipping sidecar scratch path(s) from Stage 3 commit: {joined}"


def find_worktree_sidecar_scratch(repo_dir: str) -> list[str]:
    found: list[str] = []
    if not repo_dir or not os.path.isdir(repo_dir):
        return found
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in _WALK_IGNORED_DIRS]
        rel_root = os.path.relpath(root, repo_dir)
        rel_prefix = "" if rel_root == "." else f"{rel_root.replace(os.sep, '/')}/"
        for fname in sorted(files):
            rel_path = f"{rel_prefix}{fname}"
            if is_sidecar_scratch_path(rel_path):
                found.append(rel_path)
    return sorted(found)


def _stderr_detail(result: subprocess.CompletedProcess[str], fallback: str = "") -> str:
    text = (result.stderr or result.stdout or "").strip()
    if text:
        return text
    return fallback


def _unstage_new_failure_mode_leftovers(repo: GitRepository) -> None:
    failure_modes_dir = os.path.join(repo.repo_dir, FAILURE_MODES_DIR)
    names = sorted(os.listdir(failure_modes_dir)) if os.path.isdir(failure_modes_dir) else []
    if not any(is_failure_mode_leftover(f"{FAILURE_MODES_DIR}/{name}") for name in names):
        return
    # why: the executor stages with "git add -A" and flow branches never commit calibration's failure mode files
    # why: rename detection would report a leftover beside a deleted similar failure mode file as R, not A
    staged = repo.run(
        ["diff", "--cached", "--name-only", "--no-renames", "--diff-filter=A", "-z", "--", FAILURE_MODES_DIR],
        check=False,
    )
    if staged.returncode != 0:
        detail = _stderr_detail(staged) or f"exit code {staged.returncode}"
        raise RuntimeError(f"could not inspect staged failure mode files: {detail}")
    listing = staged.stdout if isinstance(staged.stdout, str) else ""
    leftovers = [path for path in listing.split("\0") if path and is_failure_mode_leftover(path)]
    if leftovers:
        repo.reset(None, "--", *leftovers)


def unstage_sidecar_scratch(repo: GitRepository) -> list[str]:
    _unstage_new_failure_mode_leftovers(repo)
    candidates = find_worktree_sidecar_scratch(repo.repo_dir)
    if candidates:
        repo.reset(None, "--", *candidates)
    return candidates


def _is_untracked_engine_plan_entry(line: str) -> bool:
    if not line.startswith("?? "):
        return False
    path = line[3:]
    if len(path) >= 2 and path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    return path.startswith(ENGINE_OWNED_PLAN_DIR_PREFIX) and "/" in path[len(ENGINE_OWNED_PLAN_DIR_PREFIX) :]


def _foreign_status_lines(stdout: str) -> list[str]:
    return [
        line
        for line in stdout.splitlines()
        if line and not _is_untracked_engine_plan_entry(line) and not is_untracked_failure_mode_leftover(line)
    ]


def _foreign_status_entries(repo: GitRepository) -> tuple[list[str] | None, str | None]:
    status = repo.run(["status", "--porcelain", "--", ".", *_ENGINE_OWNED_EXCLUDES], check=False)
    if status.returncode != 0:
        return None, _stderr_detail(status) or f"exit code {status.returncode}"
    foreign = _foreign_status_lines(status.stdout or "")
    if not any(line.startswith("?? ") and line.rstrip('"').endswith("/") for line in foreign):
        return foreign, None
    # why: git collapses fully untracked directories, so calibration's failure mode leftovers are judged per file
    expanded = repo.run(
        ["status", "--porcelain", "--untracked-files=all", "--", ".", *_ENGINE_OWNED_EXCLUDES], check=False
    )
    if expanded.returncode != 0:
        return None, _stderr_detail(expanded) or f"exit code {expanded.returncode}"
    return _foreign_status_lines(expanded.stdout or ""), None


def _workspace_error(message: str, detail: str) -> RuntimeError:
    # why: the host replaces the shared configuration file while a container reads it, and git fails until it is back
    kind = _ConfigurationUnreadableError if _CONFIGURATION_READ_ERROR in detail else RuntimeError
    return kind(f"{message}: {detail}" if detail else message)


def _resolve_plan_branch_tip(repo: GitRepository, plan_branch: str) -> str:
    unresolved = (
        f"branch '{plan_branch}' does not resolve in the mounted workspace; the host fetches it before dispatch"
    )
    unreadable_detail = ""
    last_detail = ""
    for ref in (f"refs/remotes/origin/{plan_branch}", f"refs/heads/{plan_branch}"):
        tip = repo.rev_parse(f"{ref}^{{commit}}", verify=True)
        if tip.returncode == 0 and (tip.stdout or "").strip():
            return tip.stdout.strip()
        detail = _stderr_detail(tip)
        # why: the local branch can be older than the fetched one, so an unread fetched ref never falls back to it
        if _CONFIGURATION_READ_ERROR in detail:
            raise _workspace_error(unresolved, detail)
        if detail:
            last_detail = detail
            if not unreadable_detail and is_unreadable_object_text(detail):
                unreadable_detail = detail
    raise _workspace_error(unresolved, unreadable_detail or last_detail)


def _validated_branch_tip(repo: GitRepository, repo_dir: str, plan_branch: str) -> str:
    trusted = repo.run(["config", "--global", "--add", "safe.directory", repo_dir], check=False)
    trust_detail = _stderr_detail(trusted)
    if trusted.returncode != 0 and _CONFIGURATION_READ_ERROR in trust_detail:
        raise _workspace_error(f"mounted workspace at '{repo_dir}' could not be trusted", trust_detail)
    head_proc = repo.rev_parse("HEAD^{commit}", verify=True)
    if head_proc.returncode != 0:
        raise _workspace_error(
            f"mounted workspace at '{repo_dir}' has no readable HEAD commit", _stderr_detail(head_proc)
        )
    foreign, status_err = _foreign_status_entries(repo)
    if status_err is not None:
        raise _workspace_error(f"mounted workspace at '{repo_dir}' could not read git status", status_err)
    if foreign:
        raise RuntimeError(
            f"mounted workspace at '{repo_dir}' has uncommitted changes, which are kept on the host; commit, stash or "
            "discard them in the host worktree before executing"
        )
    return _resolve_plan_branch_tip(repo, plan_branch)


def validate_mounted_workspace(repo: GitRepository, repo_dir: str, plan_branch: str) -> str:
    def report_failed_check(error: Exception, failure: FailedAttempt) -> None:
        if failure.next_wait is None:
            raise RuntimeError(
                f"{error} ({failure.number} attempts, waited {failure.waited:g}s between them)"
            ) from error
        print(f"Workspace check failed on attempt {failure.number} ({error}); next try in {failure.next_wait:g}s.")

    retry = BoundedRetry((_ConfigurationUnreadableError,), on_failure=report_failed_check, sleep=time.sleep)
    return retry.run(lambda _attempt: _validated_branch_tip(repo, repo_dir, plan_branch))


def _resume_refusal(partial_branch: str, plan_branch_prefix: str) -> str | None:
    shaped = _PARTIAL_BRANCH_RE.match(partial_branch) and ".." not in partial_branch
    if not shaped or not partial_branch.startswith(f"{plan_branch_prefix}/E-"):
        return f"'{partial_branch}' is not an execution branch of this plan"
    return None


def _resolve_partial_branch_tip(repo: GitRepository, branch_ref: str) -> tuple[str | None, str | None]:
    tip = repo.rev_parse(f"{branch_ref}^{{commit}}", verify=True)
    if tip.returncode == 0:
        return (tip.stdout or "").strip(), None
    detail = _stderr_detail(tip)
    if detail and is_unreadable_object_text(detail):
        return None, f"could not read branch tip '{branch_ref}': {detail}"
    return None, None


def _checked_partial_head_sha(repo: GitRepository, branch_ref: str, exec_id: str) -> tuple[str | None, str | None]:
    from sandbox_executor.flow.partial_head import failed_partial_head

    sha = failed_partial_head(repo.repo_dir, branch_ref, exec_id)
    if not sha or not _SHA_RE.match(sha):
        return None, "no partial_head"
    cat_res = repo.run(["cat-file", "-e", f"{sha}^{{commit}}"], check=False)
    if cat_res.returncode != 0:
        detail = _stderr_detail(cat_res)
        suffix = f": {detail}" if detail and is_unreadable_object_text(detail) else ""
        return None, f"the partial head is not on the fetched branch{suffix}"
    return sha, None


def resolve_partial_head(
    repo: GitRepository, partial_branch: str, plan_tip: str | None, plan_branch_prefix: str
) -> ResumeStart:
    if not plan_tip:
        return ResumeStart(None, "the plan tip is unknown")
    if refusal := _resume_refusal(partial_branch, plan_branch_prefix):
        return ResumeStart(None, refusal)
    exec_id = from_branch_ref(partial_branch).rsplit("/", 1)[-1]
    branch_ref = f"refs/remotes/origin/{partial_branch}"
    sha, sha_err = _checked_partial_head_sha(repo, branch_ref, exec_id)
    if sha is None:
        return ResumeStart(None, sha_err or "no partial_head")
    intent_tip = intent_branch_tip(repo, plan_branch_prefix)
    if lineage_refusal := plan_lineage_refusal(repo, plan_tip, sha, intent_tip):
        return ResumeStart(None, lineage_refusal)
    branch_tip, tip_err = _resolve_partial_branch_tip(repo, branch_ref)
    if tip_err is not None:
        return ResumeStart(None, tip_err)
    return resume_from_branch_tip(repo, branch_tip, sha, (plan_tip, intent_tip), _ENGINE_OWNED_EXCLUDES)


def continuation_note(partial_branch: str, partial_head: str) -> str:
    return (
        f"Continuation: the working tree already holds partial work from the failed execution {partial_branch} "
        f"(commit {partial_head}); its execution notes stay on that branch. Review the existing commits and the "
        "plan's completed steps, then continue from where that run stopped rather than redoing them."
    )
