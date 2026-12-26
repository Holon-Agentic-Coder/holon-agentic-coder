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
from sandbox_executor.git_object_retry import is_unreadable_object_text
from sandbox_executor.plan_paths import bare_branch, plan_branch_of, split_plan_branch
from sandbox_executor.redaction import redact_agent_secrets
from sandbox_executor.ref_names import calibration_branch, to_branch_ref
from sandbox_executor.review_ensemble_copy_ledger import read_ledger_rows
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
_MAX_LINEAGE_PASSES = 20


@dataclass(frozen=True)
class _LedgerSchema:
    name: str
    subject_branches: tuple[str, ...]
    subject_ids: tuple[str, ...]
    expand_branches: tuple[str, ...]
    expand_ids: tuple[str, ...]


_ANCESTOR_BRANCH_FIELDS = ("parent_branch", "parent_intent_branch", "deciding_branch", "target_branch")
_ANCESTOR_ID_FIELDS = ("parent_intent_id", "parent_plan_id")

_LEDGER_SCHEMAS: tuple[_LedgerSchema, ...] = (
    _LedgerSchema(
        name="executions.jsonl",
        subject_branches=("execution_branch", "branch"),
        subject_ids=("execution_id",),
        expand_branches=("execution_branch", "branch", "plan_branch", "intent_branch", *_ANCESTOR_BRANCH_FIELDS),
        expand_ids=("plan_id", "intent_id", "parent_execution_id", *_ANCESTOR_ID_FIELDS),
    ),
    _LedgerSchema(
        name="plans.jsonl",
        subject_branches=("plan_branch", "branch"),
        subject_ids=("plan_id",),
        expand_branches=("plan_branch", "branch", "intent_branch", *_ANCESTOR_BRANCH_FIELDS),
        expand_ids=("intent_id", *_ANCESTOR_ID_FIELDS),
    ),
    _LedgerSchema(
        name="intents.jsonl",
        subject_branches=("branch", "intent_branch"),
        subject_ids=("intent_id",),
        expand_branches=("branch", "intent_branch", *_ANCESTOR_BRANCH_FIELDS),
        expand_ids=_ANCESTOR_ID_FIELDS,
    ),
)


@dataclass
class _LineageState:
    branches: set[str]
    known_bare: set[str]
    known_ids: set[str]
    stop_bare: str

    def add_branch(self, value: str) -> bool:
        changed = False
        for ancestor in _ancestor_branch_names(value):
            if ancestor not in self.branches:
                self.branches.add(ancestor)
                changed = True
            bare = bare_branch(ancestor)
            if bare and bare != self.stop_bare:
                if bare not in self.known_bare:
                    self.known_bare.add(bare)
                    changed = True
                changed = self.add_id(bare.rsplit("/", 1)[-1]) or changed
        return changed

    def add_id(self, value: str) -> bool:
        if value and value != self.stop_bare and value not in self.known_ids:
            self.known_ids.add(value)
            return True
        return False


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


def _direct_parent_branches(raw: str) -> list[str]:
    bare = bare_branch(raw)
    parent, _plan_id = split_plan_branch(bare)
    stripped = _CHILD_SUFFIX_RE.sub("", bare)
    candidates = [bare, plan_branch_of(bare), parent, stripped]
    if "/" in bare:
        head = bare.rsplit("/", 1)[0]
        if head.split("/", 1)[0].startswith(("I-", "P-", "E-")):
            candidates.append(head)
    return [candidate for candidate in candidates if candidate]


def _ancestor_branch_names(branch: str) -> set[str]:
    names: set[str] = set()
    queue = [branch]
    while queue:
        raw = _strip_ref_prefix(queue.pop())
        if not raw or raw in names:
            continue
        names.add(raw)
        queue.extend(candidate for candidate in _direct_parent_branches(raw) if candidate not in names)
    return names


def _head_branches(source: str, head_sha: str, git: GitRunner) -> set[str]:
    branches: set[str] = set()
    sym = git(["symbolic-ref", "--short", "-q", "HEAD"], cwd=source, check=False)
    head_rev = git(["rev-parse", "--verify", "-q", "HEAD"], cwd=source, check=False)
    if sym.returncode == 0 and sym.stdout.strip() and head_rev.stdout.strip() == head_sha:
        branches.add(sym.stdout.strip())
    # why: --points-at reads the object of every listed ref, so one unreadable commit of another branch fails it
    listed = git(
        ["for-each-ref", "--format=%(objectname) %(refname)", "refs/heads", "refs/remotes/origin"],
        cwd=source,
        check=True,
    )
    for line in listed.stdout.splitlines():
        object_id, _, ref = line.strip().partition(" ")
        if object_id == head_sha and ref:
            branches.add(ref)
    return branches


def _row_matches(row: Mapping[str, Any], schema: _LedgerSchema, state: _LineageState) -> bool:
    for key in schema.subject_ids:
        if (value := str(row.get(key) or "").strip()) and value in state.known_ids:
            return True
    for key in schema.subject_branches:
        if (value := str(row.get(key) or "").strip()) and bare_branch(value) in state.known_bare:
            return True
    return False


def _expand_from_row(row: Mapping[str, Any], schema: _LedgerSchema, state: _LineageState) -> bool:
    changed = False
    for key in schema.expand_branches:
        if value := str(row.get(key) or "").strip():
            changed = state.add_branch(value) or changed
    for key in schema.expand_ids:
        if value := str(row.get(key) or "").strip():
            changed = state.add_id(value) or changed
    return changed


def _ledger_lineage_branches(
    source: str, head_sha: str, seed_branches: set[str], stop_bare: str, git: GitRunner
) -> set[str]:
    tagged_rows = [
        (schema, row) for schema in _LEDGER_SCHEMAS for row in read_ledger_rows(source, head_sha, schema.name, git)
    ]
    if not tagged_rows:
        return set()
    known_bare = {bare for name in seed_branches if (bare := bare_branch(name)) and bare != stop_bare}
    known_ids = {last for bare in known_bare if (last := bare.rsplit("/", 1)[-1]) and last != stop_bare}
    state = _LineageState(set(seed_branches), known_bare, known_ids, stop_bare)
    for _ in range(_MAX_LINEAGE_PASSES):
        changed = False
        for schema, row in tagged_rows:
            if _row_matches(row, schema, state):
                changed = _expand_from_row(row, schema, state) or changed
        if not changed:
            break
    return state.branches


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
            variants.update({bare, to_branch_ref(bare), calibration_branch(bare)})
        for variant in variants:
            candidates.add(f"refs/heads/{variant}")
            candidates.add(f"refs/remotes/origin/{variant}")
    return candidates


def needed_review_refs(source: str, request: ReviewRequest, *, git: GitRunner = run_git) -> list[str]:
    explicit_refs: set[str] = set()
    base_branches: set[str] = set()
    stop_bare = ""
    if request.base_ref:
        if request.base_ref.startswith("refs/"):
            explicit_refs.add(request.base_ref)
        base_branches.update(_ancestor_branch_names(request.base_ref))
        stop_bare = bare_branch(_strip_ref_prefix(request.base_ref))
    head_seed: set[str] = set()
    for head_branch in _head_branches(source, request.head_sha, git):
        if head_branch.startswith("refs/"):
            explicit_refs.add(head_branch)
        head_seed.update(_ancestor_branch_names(head_branch))
    lineage = _ledger_lineage_branches(source, request.head_sha, head_seed, stop_bare, git)
    candidates = _candidate_full_refs(base_branches | head_seed | lineage, explicit_refs)
    if not candidates:
        return []
    listed = git(["for-each-ref", "--format=%(refname)", *sorted(candidates)], cwd=source, check=True)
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
    # why: a fetch reads every ref of the alternate while negotiating, so one unreadable foreign commit stops it
    git(["config", "core.alternateRefsCommand", "true"], cwd=tree, timeout=timeout)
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
    started: float | None = None
    for attempt in range(1, max_attempts + 1):
        lock_ctx = cfg.copy_lock if cfg.copy_lock is not None else contextlib.nullcontext()
        try:
            with lock_ctx:
                if started is None:
                    started = time.monotonic()
                ref_count = _create_copy_once(source, request, tree, cfg.timeout_seconds, cfg.git)
        except (TimeoutError, subprocess.TimeoutExpired, GitCommandError, RuntimeError, OSError, ValueError) as error:
            shutil.rmtree(tree, ignore_errors=True)
            reason = redact_agent_secrets(str(error)) or type(error).__name__
            timed_out = isinstance(error, TimeoutError | subprocess.TimeoutExpired)
            if not timed_out and not is_unreadable_object_text(reason):
                raise
            problem = "timed out" if timed_out else "could not read an object"
            if attempt < max_attempts:
                wait = _retry_wait(cfg.retry_waits, attempt)
                logger.warning(
                    "Reviewer copy %s on attempt %d/%d (%s); waiting %.1fs before retry.",
                    problem,
                    attempt,
                    max_attempts,
                    reason,
                    wait,
                )
                cfg.sleep(wait)
                continue
            elapsed = round(time.monotonic() - (started if started is not None else time.monotonic()), 3)
            logger.warning("Reviewer copy %s after %d attempts in %.3fs (%s).", problem, max_attempts, elapsed, reason)
            if timed_out:
                raise TimeoutError(f"copy timed out after {max_attempts} attempts: {reason}") from error
            waited = sum(_retry_wait(cfg.retry_waits, earlier) for earlier in range(1, max_attempts))
            spent = f"waited {waited:g}s between them, {elapsed:.1f}s in all"
            raise RuntimeError(f"copy failed after {max_attempts} attempts ({spent}): {reason}") from error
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
