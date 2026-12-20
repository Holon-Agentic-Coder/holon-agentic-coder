from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sandbox_executor.git import GitCommandError, run_git

BOOKKEEPING_PREFIXES: tuple[str, ...] = ("plans/", "executions/", "holon-knowledge/")

FileTreeState = tuple[str, str, str] | None


@dataclass(frozen=True)
class ChildApprovalRecord:
    slug: str
    merge_commit: str
    approval_fingerprint: str
    pr_number: int | None = None


@dataclass(frozen=True)
class ParentReviewDecision:
    mode: str
    reviewer_count: int
    run_full_pipeline: bool
    integration_delta_paths: tuple[str, ...]
    unapproved_paths: tuple[str, ...]
    child_approvals: tuple[ChildApprovalRecord, ...]
    reason: str


def is_parent_bookkeeping_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.startswith(BOOKKEEPING_PREFIXES)


def _clean_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _clean_pr_number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def extract_child_approvals(
    children_progress: Sequence[Mapping[str, Any]],
) -> tuple[ChildApprovalRecord, ...]:
    return tuple(
        ChildApprovalRecord(
            slug=_clean_text(entry.get("slug")),
            merge_commit=_clean_text(entry.get("merge_commit")),
            approval_fingerprint=_clean_text(entry.get("approval_fingerprint")),
            pr_number=_clean_pr_number(entry.get("pr_number")),
        )
        for entry in children_progress
    )


def _validate_ref_token(ref: str, label: str) -> str:
    clean = ref.strip()
    # why: rev-parse --verify cannot take a '--' terminator, so option-like refs must be rejected upfront
    if not clean or clean.startswith("-"):
        raise ValueError(f"invalid git ref for {label}")
    return clean


def _verify_ref(repo_dir: str, ref: str, label: str) -> str:
    clean = _validate_ref_token(ref, label)
    res = run_git(["rev-parse", "--verify", f"{clean}^{{commit}}"], cwd=repo_dir, check=True)
    resolved = res.stdout.strip()
    if not resolved:
        raise ValueError(f"empty resolution for {label}")
    return resolved


def _diff_name_only(repo_dir: str, old_ref: str, new_ref: str) -> tuple[str, ...]:
    res = run_git(["diff", "--name-only", "--no-renames", "-z", old_ref, new_ref, "--"], cwd=repo_dir, check=True)
    return tuple(sorted({entry for entry in res.stdout.split("\0") if entry}))


def _tree_states_for_paths(
    repo_dir: str,
    commit_ref: str,
    paths: Sequence[str],
) -> dict[str, FileTreeState]:
    states: dict[str, FileTreeState] = dict.fromkeys(paths)
    if not paths:
        return states
    res = run_git(["ls-tree", "-r", "-z", commit_ref, "--", *paths], cwd=repo_dir, check=True)
    for record in res.stdout.split("\0"):
        if not record:
            continue
        meta, _, rel_path = record.partition("\t")
        parts = meta.split(" ")
        if len(parts) == 3 and rel_path in states:
            states[rel_path] = (parts[0], parts[1], parts[2])
    return states


def _collect_approved_child_states(
    repo_dir: str,
    child_merge_commits: Sequence[str],
) -> dict[str, set[FileTreeState]]:
    approved: dict[str, set[FileTreeState]] = {}
    for index, raw_commit in enumerate(child_merge_commits):
        commit_sha = _verify_ref(repo_dir, raw_commit, f"child_merge_commit[{index}]")
        parent_sha = _verify_ref(repo_dir, f"{commit_sha}^1", f"child_merge_commit[{index}]^1")
        child_paths = [
            path for path in _diff_name_only(repo_dir, parent_sha, commit_sha) if not is_parent_bookkeeping_path(path)
        ]
        child_states = _tree_states_for_paths(repo_dir, commit_sha, child_paths)
        for path, state in child_states.items():
            approved.setdefault(path, set()).add(state)
    return approved


def compute_integration_delta(
    repo_dir: str,
    base_ref: str,
    parent_head: str,
    child_merge_commits: Sequence[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    resolved_base = _verify_ref(repo_dir, base_ref, "base_ref")
    resolved_head = _verify_ref(repo_dir, parent_head, "parent_head")
    approved_states = _collect_approved_child_states(repo_dir, child_merge_commits)
    parent_changed = _diff_name_only(repo_dir, resolved_base, resolved_head)
    integration_delta_paths = tuple(path for path in parent_changed if is_parent_bookkeeping_path(path))
    non_bookkeeping = [path for path in parent_changed if not is_parent_bookkeeping_path(path)]
    parent_states = _tree_states_for_paths(repo_dir, resolved_head, non_bookkeeping)
    unapproved = tuple(
        path
        for path in non_bookkeeping
        if path not in approved_states or parent_states[path] not in approved_states[path]
    )
    return integration_delta_paths, unapproved


def _full_review_decision(
    child_approvals: tuple[ChildApprovalRecord, ...],
    reason: str,
    integration_delta_paths: tuple[str, ...] = (),
    unapproved_paths: tuple[str, ...] = (),
) -> ParentReviewDecision:
    return ParentReviewDecision(
        mode="full",
        reviewer_count=3,
        run_full_pipeline=True,
        integration_delta_paths=integration_delta_paths,
        unapproved_paths=unapproved_paths,
        child_approvals=child_approvals,
        reason=reason,
    )


def _missing_child_approval_reason(child_approvals: tuple[ChildApprovalRecord, ...]) -> str | None:
    if not child_approvals:
        return "no child approvals recorded"
    missing_fingerprints = [c.slug or "<unknown>" for c in child_approvals if not c.approval_fingerprint]
    if missing_fingerprints:
        return f"missing child approval_fingerprint for: {', '.join(missing_fingerprints)}"
    missing_commits = [c.slug or "<unknown>" for c in child_approvals if not c.merge_commit]
    if missing_commits:
        return f"missing child merge_commit for: {', '.join(missing_commits)}"
    return None


def classify_parent_review_scope(
    repo_dir: str,
    base_ref: str,
    parent_head: str,
    children_progress: Sequence[Mapping[str, Any]],
) -> ParentReviewDecision:
    child_approvals = extract_child_approvals(children_progress)
    missing_reason = _missing_child_approval_reason(child_approvals)
    if missing_reason is not None:
        return _full_review_decision(child_approvals, missing_reason)
    child_commits = tuple(record.merge_commit for record in child_approvals)
    try:
        integration_delta_paths, unapproved_paths = compute_integration_delta(
            repo_dir,
            base_ref,
            parent_head,
            child_commits,
        )
    except (GitCommandError, OSError, TimeoutError, ValueError) as exc:
        return _full_review_decision(child_approvals, f"failed to compute integration delta: {exc}")
    if unapproved_paths:
        return _full_review_decision(
            child_approvals,
            f"unapproved non-bookkeeping changes outside child diffs: {', '.join(unapproved_paths)}",
            integration_delta_paths=integration_delta_paths,
            unapproved_paths=unapproved_paths,
        )
    return ParentReviewDecision(
        mode="scoped_one_reviewer",
        reviewer_count=1,
        run_full_pipeline=True,
        integration_delta_paths=integration_delta_paths,
        unapproved_paths=(),
        child_approvals=child_approvals,
        reason="parent diff matches approved child diffs plus bookkeeping only",
    )
