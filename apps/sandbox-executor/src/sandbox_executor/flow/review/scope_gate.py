from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.gate_correction_rows import _vetted_widening
from sandbox_executor.git import EMPTY_DIFF_EXCLUDES, is_generated_path, is_metadata_path, resolve_ref, run_git
from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.intent_scope_bound import intent_scope_bound
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, normalise_touch_path, out_of_set_files

if TYPE_CHECKING:
    from sandbox_executor.flow.stages.recorded_touch_sets import _RecordedTouchSet

_OUTSIDE_SCOPE_BLOCKER = "changed file outside intent scope and plan touch set"
# why: equal to recorded_touch_sets statuses; a runtime import would load flow.stages for entrypoint.review_loop.
_NO_STATE = "no_state"
_ORIGIN_UNREACHABLE = "origin_unreachable"
# why: carried_findings owns this halt record, but importing it would close an import cycle through the resolver.
_BLOCKED_ON_KEY = "blocked_on"


def _extract_raw_paths(items: Sequence[Any]) -> list[str]:
    paths: list[str] = []
    for item in items:
        if isinstance(item, str):
            paths.append(item)
        elif isinstance(item, Mapping) and isinstance(item.get("path"), str):
            paths.append(item["path"])
    return paths


def _normalised_entries(raw_items: Any) -> tuple[TouchSetEntry, ...]:
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        return ()
    entries: list[TouchSetEntry] = []
    seen: set[str] = set()
    for raw in _extract_raw_paths(raw_items):
        clean = normalise_touch_path(scope_path(raw))
        if clean and clean not in seen:
            seen.add(clean)
            entries.append(TouchSetEntry(clean))
    return tuple(entries)


def _intent_scope_entries(context: FlowContext) -> tuple[TouchSetEntry, ...]:
    bound = intent_scope_bound(context.intent_data)
    return () if bound is None else _normalised_entries(bound)


def _resolve_base_sha(repo_dir: str, base_name: str) -> str | None:
    candidates = (base_name,) if base_name.startswith("origin/") else (f"origin/{base_name}", base_name)
    for candidate in candidates:
        sha = resolve_ref(repo_dir, candidate)
        if sha is not None:
            return sha
    return None


def _is_ignored_path(path: str) -> bool:
    clean = normalise_touch_path(path)
    if not clean or is_metadata_path(clean) or is_generated_path(clean):
        return True
    return any(clean == prefix.rstrip("/") or clean.startswith(prefix) for prefix in EMPTY_DIFF_EXCLUDES)


def _changed_code_paths(repo_dir: str, base_sha: str, head_sha: str) -> list[str] | None:
    merge_base_res = run_git(["merge-base", base_sha, head_sha], cwd=repo_dir, check=False)
    merge_base = (merge_base_res.stdout or "").strip()
    if merge_base_res.returncode != 0 or not merge_base:
        return None
    diff_res = run_git(
        ["diff", "--name-only", "--no-renames", "-z", merge_base, head_sha, "--"],
        cwd=repo_dir,
        check=False,
    )
    if diff_res.returncode != 0:
        return None
    raw_paths = (diff_res.stdout or "").split("\0")
    return list(dict.fromkeys(p for p in raw_paths if p and not _is_ignored_path(p)))


@dataclass(frozen=True)
class _GateTouchSet:
    allowed: TouchSet
    recorded: _RecordedTouchSet | None


def _recorded_plan_entries(
    context: FlowContext, repo_dir: str, head_sha: str
) -> tuple[tuple[TouchSetEntry, ...], _RecordedTouchSet | None]:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.recorded_touch_sets import _recorded_touch_set
    from sandbox_executor.flow.stages.touch_set_guard import _effective_plan_branch

    plan_branch = _effective_plan_branch(context)
    if not plan_branch:
        return (), None
    recorded = _recorded_touch_set(context, repo_dir, plan_branch)
    return _vetted_widening(context, repo_dir, head_sha, recorded, plan_branch), recorded


def _allowed_touch_set(
    context: FlowContext, repo_dir: str, head_sha: str, scope_entries: tuple[TouchSetEntry, ...]
) -> _GateTouchSet:
    intent_data = context.intent_data or {}
    expansion_entries = _normalised_entries(intent_data.get("scope_expansion"))
    plan_entries, recorded = _recorded_plan_entries(context, repo_dir, head_sha)
    merged: list[TouchSetEntry] = []
    seen: set[str] = set()
    for entry in (*scope_entries, *expansion_entries, *plan_entries):
        if entry.path and entry.path not in seen:
            seen.add(entry.path)
            merged.append(entry)
    return _GateTouchSet(TouchSet(tuple(merged)), recorded)


def _violation_blockers(violations: list[str], recorded: _RecordedTouchSet | None) -> tuple[str, ...]:
    if recorded is None or recorded.status not in (_NO_STATE, _ORIGIN_UNREACHABLE):
        return tuple(f"{_OUTSIDE_SCOPE_BLOCKER}: {path}" for path in violations)
    way_on = (
        "retry once origin is reachable"
        if recorded.status == _ORIGIN_UNREACHABLE
        else "the way on is a re-plan that records it in the touch set"
    )
    detail = f"({recorded.refused_reason}; {way_on})"
    return tuple(f"{_OUTSIDE_SCOPE_BLOCKER}: {path} {detail}" for path in violations)


def _halt_for_replan(context: FlowContext, head_sha: str, blockers: tuple[str, ...]) -> None:
    context.review_state[_BLOCKED_ON_KEY] = {"head_sha": head_sha, "finding_ids": [], "reason": "; ".join(blockers)}


def scope_gate_blockers(
    context: FlowContext,
    repo_dir: str,
    head: str | None,
    *,
    base_branch: str | None = None,
) -> tuple[str, ...]:
    if not repo_dir or not os.path.exists(os.path.join(repo_dir, ".git")):
        return ()
    head_sha = resolve_ref(repo_dir, head) if head else None
    scope_entries = _intent_scope_entries(context)
    if head_sha is None or not scope_entries:
        return ()
    intent_data = context.intent_data or {}
    base_name = str(base_branch or intent_data.get("target_branch") or "main").strip() or "main"
    base_sha = _resolve_base_sha(repo_dir, base_name)
    if base_sha is None:
        return ()
    changed = _changed_code_paths(repo_dir, base_sha, head_sha)
    if not changed:
        return ()
    gate_set = _allowed_touch_set(context, repo_dir, head_sha, scope_entries)
    violations = out_of_set_files(gate_set.allowed, changed)
    if not violations:
        return ()
    blockers = _violation_blockers(violations, gate_set.recorded)
    if gate_set.recorded is not None and gate_set.recorded.status == _NO_STATE:
        _halt_for_replan(context, head_sha, blockers)
    return blockers
