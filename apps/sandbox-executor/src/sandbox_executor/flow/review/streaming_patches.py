from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from typing import Any

from sandbox_executor.flow.review import carried_findings, fixed_run_failures
from sandbox_executor.git import run_git

_PATCH_FAILED_RE = re.compile(r"^error:\s+patch failed:\s+(.+?):\d+", re.MULTILINE)
_PATCH_APPLY_RE = re.compile(
    r"^error:\s+(.+?):\s+(?:patch does not apply|already exists in working directory|does not exist in index)",
    re.MULTILINE,
)
_DIFF_HEADER_RE = re.compile(r"^diff --git a/.+? b/(.+)$", re.MULTILINE)


def _raw_supplied_dispositions(raw: Any) -> bool:
    if isinstance(raw, Mapping):
        return "dispositions" in raw
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return True
    return bool(getattr(raw, "dispositions", ()))


def _legacy_uncommitted_patch(worktree: str, base: str, committed: bool) -> tuple[str, str | None]:
    if committed:
        return run_git(["diff", "--binary", f"{base}..HEAD"], cwd=worktree).stdout, None
    # why: frozen test_consolidated_tree_verification.py uses test doubles that omit dispositions and write
    # why: uncommitted files into the worktree without creating a commit.
    run_git(["add", "-A"], cwd=worktree)
    return run_git(["diff", "--cached", "--binary", base], cwd=worktree).stdout, None


_PARTIAL_ISOLATION_MARKER = "mixed applied and open"


def _partial_isolation_reason(dispositions: Sequence[Any]) -> str | None:
    for item in dispositions:
        evidence = str(getattr(item, "evidence", "") or "").strip()
        if _PARTIAL_ISOLATION_MARKER in evidence:
            return evidence
    return None


def _extract_issue_patch(
    worktree: str,
    base_sha: str,
    outcome: Any,
    *,
    allow_legacy_uncommitted: bool = False,
) -> tuple[str, str | None]:
    if not worktree or getattr(outcome, "error", None):
        return "", None
    head = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=worktree, check=False).stdout.strip()
    base = run_git(["rev-parse", "--verify", f"{base_sha}^{{commit}}"], cwd=worktree, check=False).stdout.strip()
    base = base or base_sha
    committed = bool(head and head != base)
    if allow_legacy_uncommitted:
        return _legacy_uncommitted_patch(worktree, base, committed)
    dispositions = getattr(outcome, "dispositions", ()) or ()
    if not any(getattr(d, "disposition", None) == "applied" for d in dispositions):
        return "", _partial_isolation_reason(dispositions)
    if not committed:
        return "", "applied finding has no commit"
    patch = run_git(["diff", "--binary", f"{base}..HEAD"], cwd=worktree).stdout
    return (patch, None) if patch.strip() else ("", "committed diff is empty")


def _conflict_paths(worktree: str, patch_text: str, stderr_text: str) -> tuple[str, ...]:
    found: set[str] = set()
    unmerged = run_git(["diff", "--name-only", "--diff-filter=U"], cwd=worktree, check=False).stdout
    found.update(line.strip() for line in unmerged.splitlines() if line.strip())
    for pattern in (_PATCH_FAILED_RE, _PATCH_APPLY_RE):
        found.update(match.group(1).strip() for match in pattern.finditer(stderr_text) if match.group(1).strip())
    if not found:
        found.update(match.group(1).strip() for match in _DIFF_HEADER_RE.finditer(patch_text) if match.group(1).strip())
    return tuple(sorted(found))


def _try_apply_patch(worktree: str, patch_text: str, snapshot: str) -> tuple[str | None, tuple[str, ...]]:
    handle, patch_file = tempfile.mkstemp(prefix="holon-stream-", suffix=".diff")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(patch_text)
        proc = run_git(["apply", "--3way", patch_file], cwd=worktree, check=False)
        if proc.returncode != 0:
            paths = _conflict_paths(worktree, patch_text, proc.stderr or "")
            run_git(["read-tree", "--reset", "-u", snapshot], cwd=worktree, check=False)
            run_git(["clean", "-fd"], cwd=worktree, check=False)
            return None, paths
        run_git(["add", "-A"], cwd=worktree)
        return run_git(["write-tree"], cwd=worktree).stdout.strip(), ()
    finally:
        with contextlib.suppress(OSError):
            os.remove(patch_file)


def _entry_test_ids(entry: Mapping[str, Any]) -> tuple[str, ...]:
    raw = entry.get("failing_test_ids")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    return tuple(dict.fromkeys(str(item).strip() for item in raw if isinstance(item, str) and item.strip()))


def _group_ci_defect_entries(entries: Sequence[Mapping[str, Any]]) -> list[list[dict[str, Any]]]:
    groups: list[tuple[set[str], list[dict[str, Any]]]] = []
    for entry in entries:
        ids = set(_entry_test_ids(entry))
        if not ids:
            groups.append((set(), [dict(entry)]))
            continue
        matching = [idx for idx, (group_ids, _items) in enumerate(groups) if group_ids & ids]
        if not matching:
            groups.append((ids, [dict(entry)]))
            continue
        merged_ids = set(ids)
        merged_items: list[dict[str, Any]] = []
        for idx in matching:
            merged_ids.update(groups[idx][0])
            merged_items.extend(groups[idx][1])
        merged_items.append(dict(entry))
        groups[matching[0]] = (merged_ids, merged_items)
        for idx in reversed(matching[1:]):
            del groups[idx]
    return [items for _ids, items in groups]


def _downgrade_dropped_dispositions(dispositions: Sequence[Any], reason_text: str) -> tuple[Any, ...]:
    updated: list[Any] = []
    for item in dispositions:
        if getattr(item, "disposition", None) == "applied":
            updated.append(dataclasses.replace(item, disposition="open", commit_sha=None, evidence=reason_text))
        else:
            updated.append(item)
    return tuple(updated)


def _annotate_dropped_findings(findings: Sequence[Any], reason_text: str) -> tuple[Any, ...]:
    note = f"[Previous patch dropped: {reason_text}]"
    annotated: list[Any] = []
    for row in findings:
        rec = str(getattr(row, "recommendation", "") or "").strip()
        if note in rec:
            annotated.append(row)
        else:
            annotated.append(dataclasses.replace(row, recommendation=f"{rec} {note}".strip()))
    return tuple(annotated)


def _match_claimed_ci_group(
    group: list[dict[str, Any]], claimed: Mapping[str, Any]
) -> tuple[Any | None, list[dict[str, Any]]]:
    all_ids = tuple(dict.fromkeys(tid for e in group for tid in _entry_test_ids(e)))
    owners = {id(claimed[tid]): claimed[tid] for tid in all_ids if tid in claimed}
    if all_ids and len(owners) == 1 and all(tid in claimed for tid in all_ids):
        return next(iter(owners.values())), []
    if not owners:
        return None, group
    filtered: list[dict[str, Any]] = []
    for entry in group:
        uncovered = [tid for tid in _entry_test_ids(entry) if tid not in claimed]
        if uncovered:
            filtered.append({**entry, "failing_test_ids": uncovered})
    return None, filtered


def _merge_dropped_carried(base_carried: Sequence[Any], dropped_findings: Sequence[Any]) -> list[Any]:
    sig = carried_findings.finding_signature
    by_sig = {sig(row.severity, row.path, row.line, row.summary): row for row in dropped_findings}
    merged = [by_sig.pop(sig(row.severity, row.path, row.line, row.summary), row) for row in base_carried]
    merged.extend(by_sig.values())
    return merged


def _outcome_dispositions(
    ok: Sequence[Any],
    applied_landed: Sequence[str],
    drop_by_key: Mapping[str, str],
) -> tuple[Any, ...]:
    landed = set(applied_landed)
    result: list[Any] = []
    for issue in ok:
        disps = getattr(issue.outcome, "dispositions", ()) or ()
        if issue.issue_key in landed:
            result.extend(disps)
        elif issue.issue_key in drop_by_key:
            result.extend(_downgrade_dropped_dispositions(disps, drop_by_key[issue.issue_key]))
        else:
            result.extend(d for d in disps if getattr(d, "disposition", None) != "applied")
    return tuple(result)


def _dropped_findings_for(ok: Sequence[Any], drop_by_key: Mapping[str, str]) -> tuple[Any, ...]:
    rows: list[Any] = []
    for issue in ok:
        if issue.issue_key in drop_by_key:
            rows.extend(_annotate_dropped_findings(issue.findings, drop_by_key[issue.issue_key]))
    return tuple(rows)


def _resolved_check_names(ok: Sequence[Any], applied_landed: Sequence[str]) -> tuple[str, ...]:
    landed = set(applied_landed)
    names: list[str] = []
    for issue in ok:
        if issue.issue_key not in landed:
            continue
        issue_names = getattr(issue, "check_names", ()) or (
            (issue.check_name,) if getattr(issue, "check_name", "") else ()
        )
        names.extend(issue_names)
    return tuple(dict.fromkeys(names))


def _ci_group_spec(iteration: int, group: list[dict[str, Any]]) -> tuple[str, tuple[str, ...], tuple[str, ...], Any]:
    names = tuple(dict.fromkeys(str(e["name"]) for e in group if e.get("name")))
    test_ids = tuple(dict.fromkeys(tid for e in group for tid in _entry_test_ids(e)))
    carried = [fixed_run_failures._handover_finding(iteration, group)]
    row = fixed_run_failures.deserialize_carried(carried)[0][0]
    key = f"ci-tests:{'|'.join(sorted(test_ids))}" if test_ids else f"ci:{names[0]}"
    return key, names, test_ids, row
