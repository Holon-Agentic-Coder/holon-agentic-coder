from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.context import FlowContext
from sandbox_executor.flow.review.gate_correction_rows import _vetted_plan_entries
from sandbox_executor.git import EMPTY_DIFF_EXCLUDES, is_generated_path, is_metadata_path, resolve_ref, run_git
from sandbox_executor.intent_payload_rules import scope_path
from sandbox_executor.intent_scope_bound import intent_scope_bound
from sandbox_executor.touch_set import TouchSet, TouchSetEntry, normalise_touch_path, out_of_set_files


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


def _recorded_plan_entries(context: FlowContext, repo_dir: str, head_sha: str) -> tuple[TouchSetEntry, ...]:
    # why: lazy import keeps entrypoint.review_loop from loading flow.stages at import time.
    from sandbox_executor.flow.stages.touch_set_guard import _effective_plan_branch, _resolve_plan_touch_set

    plan_branch = _effective_plan_branch(context)
    if not plan_branch:
        return ()
    recorded = _resolve_plan_touch_set(context, repo_dir, plan_branch, head_sha)
    resolved = recorded.entries if recorded is not None else ()
    return _vetted_plan_entries(context, repo_dir, plan_branch, head_sha, resolved)


def _allowed_touch_set(
    context: FlowContext, repo_dir: str, head_sha: str, scope_entries: tuple[TouchSetEntry, ...]
) -> TouchSet:
    intent_data = context.intent_data or {}
    expansion_entries = _normalised_entries(intent_data.get("scope_expansion"))
    plan_entries = _recorded_plan_entries(context, repo_dir, head_sha)
    merged: list[TouchSetEntry] = []
    seen: set[str] = set()
    for entry in (*scope_entries, *expansion_entries, *plan_entries):
        if entry.path and entry.path not in seen:
            seen.add(entry.path)
            merged.append(entry)
    return TouchSet(tuple(merged))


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
    allowed = _allowed_touch_set(context, repo_dir, head_sha, scope_entries)
    violations = out_of_set_files(allowed, changed)
    return tuple(f"changed file outside intent scope and plan touch set: {path}" for path in violations)
