from __future__ import annotations

import contextlib
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from sandbox_executor.git import GitCommandError, run_git
from sandbox_executor.ledger import read_merged_rows_at_ref
from sandbox_executor.plan_paths import bare_branch, plan_branch_of, split_plan_branch
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.review_request import ReviewRequest

__all__ = [
    "COPY_MAX_ATTEMPTS",
    "COPY_RETRY_WAITS_SECONDS",
    "COPY_TIMEOUT_SECONDS",
    "CopyConfig",
    "needed_review_refs",
    "prepare_reviewer_copy",
]

logger = logging.getLogger(__name__)

COPY_TIMEOUT_SECONDS = 300
COPY_MAX_ATTEMPTS = 3
COPY_RETRY_WAITS_SECONDS: tuple[float, ...] = (5.0, 15.0)
# why: another uid may own the workspace, and git hides the caller's `-c` settings from the upload-pack it starts. The
# why: wildcard covers only the source, the one repository upload-pack opens; clone and fetch check different paths.
_UPLOAD_PACK = "--upload-pack=git -c 'safe.directory=*' upload-pack"
_CHILD_SUFFIX_RE = re.compile(r"--\d+-[^/]+$")
_REF_PREFIXES = ("refs/remotes/origin/", "refs/heads/", "origin/")
_BRANCH_FIELDS = ("branch", "execution_branch", "plan_branch", "intent_branch", "parent_branch", "target_branch")
_ID_FIELDS = ("execution_id", "plan_id", "intent_id", "parent_intent_id")
_LEDGER_NAMES = ("executions.jsonl", "plans.jsonl", "intents.jsonl")
_MAX_LINEAGE_PASSES = 20

GitRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class CopyConfig:
    timeout_seconds: int = COPY_TIMEOUT_SECONDS
    max_attempts: int = COPY_MAX_ATTEMPTS
    retry_waits: tuple[float, ...] = COPY_RETRY_WAITS_SECONDS
    copy_lock: threading.Lock | None = None
    sleep: Callable[[float], None] = time.sleep
    git: GitRunner = run_git


def _strip_ref_prefix(name: str) -> str:
    cleaned = name.strip()
    for prefix in _REF_PREFIXES:
        if cleaned.startswith(prefix):
            return cleaned[len(prefix) :].strip("/")
    return cleaned.strip("/")


def _ancestor_branch_names(branch: str) -> set[str]:
    names: set[str] = set()
    queue = [branch]
    while queue:
        current = queue.pop()
        raw = _strip_ref_prefix(current)
        if not raw or raw in names:
            continue
        names.add(raw)
        bare = bare_branch(raw)
        if bare and bare not in names:
            queue.append(bare)
        plan = plan_branch_of(bare)
        if plan and plan not in names:
            queue.append(plan)
        parent, _plan_id = split_plan_branch(bare)
        if parent and parent not in names:
            queue.append(parent)
        stripped = _CHILD_SUFFIX_RE.sub("", bare)
        if stripped and stripped != bare and stripped not in names:
            queue.append(stripped)
        if "/" in bare:
            head = bare.rsplit("/", 1)[0]
            if head and head not in names and head.split("/", 1)[0].startswith(("I-", "P-", "E-")):
                queue.append(head)
    return names


def _head_branches(source: str, head_sha: str, git: GitRunner) -> set[str]:
    branches: set[str] = set()
    sym = git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=source, check=False)
    head_rev = git(["rev-parse", "--verify", "-q", "HEAD"], cwd=source, check=False)
    if sym.returncode == 0 and sym.stdout.strip() and head_rev.stdout.strip() == head_sha:
        branches.add(sym.stdout.strip())
    pointed = git(
        ["for-each-ref", "--points-at", head_sha, "--format=%(refname)", "refs/heads", "refs/remotes/origin"],
        cwd=source,
        check=False,
    )
    if pointed.returncode == 0:
        for ref in pointed.stdout.splitlines():
            if ref.strip():
                branches.add(ref.strip())
    return branches


def _read_ledger_rows(source: str, head_sha: str, ledger_name: str, git: GitRunner) -> list[dict[str, Any]]:
    try:
        return read_merged_rows_at_ref(source, head_sha, ledger_name, git=git)
    except (GitCommandError, RuntimeError, TimeoutError, OSError, ValueError):
        return []


def _row_matches(row: Mapping[str, Any], known_bare: set[str], known_ids: set[str]) -> bool:
    for key in _ID_FIELDS:
        value = str(row.get(key) or "").strip()
        if value and value in known_ids:
            return True
    for key in _BRANCH_FIELDS:
        value = str(row.get(key) or "").strip()
        if value and bare_branch(value) in known_bare:
            return True
    return False


def _expand_from_row(row: Mapping[str, Any], branches: set[str], known_bare: set[str], known_ids: set[str]) -> bool:
    changed = False
    for key in _BRANCH_FIELDS:
        value = str(row.get(key) or "").strip()
        if not value:
            continue
        for ancestor in _ancestor_branch_names(value):
            if ancestor not in branches:
                branches.add(ancestor)
                changed = True
            bare = bare_branch(ancestor)
            if bare and bare not in known_bare:
                known_bare.add(bare)
                changed = True
            last = bare.rsplit("/", 1)[-1] if bare else ""
            if last and last not in known_ids:
                known_ids.add(last)
                changed = True
    for key in _ID_FIELDS:
        value = str(row.get(key) or "").strip()
        if value and value not in known_ids:
            known_ids.add(value)
            changed = True
    return changed


def _ledger_lineage_branches(source: str, head_sha: str, seed_branches: set[str], git: GitRunner) -> set[str]:
    rows: list[dict[str, Any]] = []
    for ledger_name in _LEDGER_NAMES:
        rows.extend(_read_ledger_rows(source, head_sha, ledger_name, git))
    if not rows:
        return set()
    branches = set(seed_branches)
    known_bare = {bare_branch(name) for name in branches if bare_branch(name)}
    known_ids = {bare.rsplit("/", 1)[-1] for bare in known_bare if bare}
    for _ in range(_MAX_LINEAGE_PASSES):
        changed = False
        for row in rows:
            if _row_matches(row, known_bare, known_ids):
                changed = _expand_from_row(row, branches, known_bare, known_ids) or changed
        if not changed:
            break
    return branches


def _candidate_full_refs(branches: Iterable[str], explicit_refs: Iterable[str]) -> set[str]:
    candidates = {ref for ref in explicit_refs if ref.startswith("refs/")}
    for branch in branches:
        if branch.startswith("refs/"):
            candidates.add(branch)
        raw = _strip_ref_prefix(branch)
        if not raw:
            continue
        bare = bare_branch(raw)
        variants = {raw}
        if bare:
            variants.update({bare, f"{bare}/_", f"{bare}/calibrated"})
        for variant in variants:
            candidates.add(f"refs/heads/{variant}")
            candidates.add(f"refs/remotes/origin/{variant}")
    return candidates


def needed_review_refs(source: str, request: ReviewRequest, *, git: GitRunner = run_git) -> list[str]:
    explicit_refs: set[str] = set()
    seed_branches: set[str] = set()
    if request.base_ref:
        if request.base_ref.startswith("refs/"):
            explicit_refs.add(request.base_ref)
        seed_branches.update(_ancestor_branch_names(request.base_ref))
    for head_branch in _head_branches(source, request.head_sha, git):
        if head_branch.startswith("refs/"):
            explicit_refs.add(head_branch)
        seed_branches.update(_ancestor_branch_names(head_branch))
    all_branches = seed_branches | _ledger_lineage_branches(source, request.head_sha, seed_branches, git)
    candidates = _candidate_full_refs(all_branches, explicit_refs)
    if not candidates:
        return []
    listed = git(["for-each-ref", "--format=%(refname)", *sorted(candidates)], cwd=source, check=False)
    if listed.returncode != 0:
        return []
    # why: for-each-ref treats positional arguments as prefixes, so exact membership filters out sibling branches.
    return sorted({ref.strip() for ref in listed.stdout.splitlines() if ref.strip() in candidates})


def _create_copy_once(source: str, request: ReviewRequest, tree: str, timeout: int, git: GitRunner) -> int:
    common_dir = git(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=source,
        check=True,
        timeout=timeout,
    ).stdout.strip()
    git(["init", "--quiet", tree], timeout=timeout)
    alternates = os.path.join(tree, ".git", "objects", "info", "alternates")
    os.makedirs(os.path.dirname(alternates), exist_ok=True)
    with open(alternates, "w", encoding="utf-8") as handle:
        handle.write(f"{os.path.join(common_dir, 'objects')}\n")
    # why: git refuses to fetch into the branch HEAD points to, so detach onto head_sha (readable via alternates) first.
    git(["checkout", "--quiet", "--detach", request.head_sha], cwd=tree, timeout=timeout)
    refs = needed_review_refs(source, request, git=git)
    if refs:
        refspecs = [f"+{ref}:{ref}" for ref in refs]
        git(
            ["fetch", "--quiet", "--no-tags", _UPLOAD_PACK, source, *refspecs],
            cwd=tree,
            timeout=timeout,
        )
    origin = git(["remote", "get-url", "origin"], cwd=source, check=False)
    if origin.returncode == 0 and origin.stdout.strip():
        git(["remote", "add", "origin", origin.stdout.strip()], cwd=tree)
    return len(refs)


def _retry_wait(waits: tuple[float, ...], attempt: int) -> float:
    if not waits:
        return 0.0
    return waits[min(attempt - 1, len(waits) - 1)]


def prepare_reviewer_copy(
    request: ReviewRequest,
    tree: str,
    *,
    config: CopyConfig | None = None,
) -> float:
    cfg = config or CopyConfig()
    source = os.path.abspath(request.repo_dir)
    max_attempts = max(1, cfg.max_attempts)
    started = time.monotonic()
    for attempt in range(1, max_attempts + 1):
        lock_ctx = cfg.copy_lock if cfg.copy_lock is not None else contextlib.nullcontext()
        try:
            with lock_ctx:
                ref_count = _create_copy_once(source, request, tree, cfg.timeout_seconds, cfg.git)
        except (TimeoutError, subprocess.TimeoutExpired) as error:
            shutil.rmtree(tree, ignore_errors=True)
            reason = redact_agent_secrets(str(error)) or type(error).__name__
            if attempt < max_attempts:
                wait = _retry_wait(cfg.retry_waits, attempt)
                logger.warning(
                    "Reviewer copy timed out on attempt %d/%d (%s); waiting %.1fs before retry.",
                    attempt,
                    max_attempts,
                    reason,
                    wait,
                )
                cfg.sleep(wait)
                continue
            elapsed = round(time.monotonic() - started, 3)
            logger.warning("Reviewer copy timed out after %d attempts in %.3fs (%s).", max_attempts, elapsed, reason)
            raise TimeoutError(f"copy timed out after {max_attempts} attempts: {reason}") from error
        except (GitCommandError, RuntimeError, OSError, ValueError):
            shutil.rmtree(tree, ignore_errors=True)
            raise
        elapsed = round(time.monotonic() - started, 3)
        logger.info(
            "Prepared reviewer copy in %.3fs (%d refs, attempt %d/%d).",
            elapsed,
            ref_count,
            attempt,
            max_attempts,
        )
        return elapsed
    raise TimeoutError(f"copy timed out after {max_attempts} attempts")
